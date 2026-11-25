import pytest

from diskagent.classify import _REASON_DOCKER, _REASON_DOWNLOAD
from diskagent.quickwins import MAX_PATHS, quick_wins
from diskagent.store import FileRow, FolderRow, Store

MB = 1024 ** 2
GB = 1024 ** 3
DAY = 86400.0
NOW = 1_800_000_000.0
HOME = "C:\\Users\\info"
OLD = NOW - 1100 * DAY


def fr(path, size, mtime=NOW, atime=None, type="other", safety="check", reason="", dup=None):
    return FileRow(path, size, mtime, mtime if atime is None else atime, type, safety, reason, dup)


def fo(path, size, newest=NOW, log=0, safety="check", parent="?"):
    if parent == "?":
        parent = path.rsplit("\\", 1)[0] if path.count("\\") > 1 else None
    return FolderRow(path, parent, path.rsplit("\\", 1)[-1], size, 1, newest, log, safety, "")


@pytest.fixture
def make(tmp_path):
    stores = []

    def build(files=(), folders=(), atime_reliable=False, threshold=250 * MB):
        s = Store.create(tmp_path / f"s{len(stores)}.db")
        stores.append(s)
        s.set_meta(threshold_bytes=threshold, atime_reliable=atime_reliable)
        s.add_files(list(files))
        s.add_folders(list(folders))
        return s

    yield build
    for s in stores:
        s.close()


def by_id(cards):
    return {c.id: c for c in cards}


def test_empty_store_has_no_cards(make):
    assert quick_wins(make(), NOW, HOME) == []


def test_docker_disk(make):
    p = "C:\\Users\\info\\AppData\\Local\\Docker\\wsl\\data\\ext4.vhdx"
    other = "C:\\Users\\info\\AppData\\Local\\Docker\\wsl\\main\\x.vhdx"
    card = by_id(quick_wins(make([fr(p, 30 * GB, type="disk_image", safety="keep", reason=_REASON_DOCKER),
                                   fr(other, 2 * GB, type="disk_image", safety="keep", reason=_REASON_DOCKER),
                                   fr("C:\\x\\plain.vhdx", GB)]), NOW, HOME))["docker_disk"]
    assert (card.kind, card.bytes, card.count) == ("info", 32 * GB, 2)
    assert card.paths[0] == p
    assert "docker system prune" in card.detail and "stt, vision, stems, voice" in card.detail
    assert card.commands[:4] == ["docker builder prune", "docker image prune", "wsl --shutdown", "diskpart"]
    assert f'select vdisk file="{p}"' in card.commands
    assert card.commands[-5:] == [f'select vdisk file="{other}"', "attach vdisk readonly",
                                  "compact vdisk", "detach vdisk", "exit"]


def test_hibernation(make):
    card = by_id(quick_wins(make([fr("C:\\hiberfil.sys", 6 * GB, safety="keep", reason="Windows system file")]),
                            NOW, HOME))["hibernation"]
    assert (card.kind, card.bytes, card.commands) == ("info", 6 * GB, ["powercfg /h off"])
    assert "Fast Startup" in card.detail


def test_downloads_installers(make):
    d = "C:\\Users\\info\\Downloads\\"
    cards = by_id(quick_wins(make([fr(d + "a.exe", 300 * MB, safety="safe", reason=_REASON_DOWNLOAD),
                                   fr(d + "b.zip", 400 * MB, safety="check"),
                                   fr("C:\\t\\c.dmp", 500 * MB, safety="safe", reason="Crash dump")]),
                             NOW, HOME))
    card = cards["downloads_installers"]
    assert (card.kind, card.bytes, card.count, card.paths) == ("select", 300 * MB, 1, [d + "a.exe"])


def test_untouched_2y_uses_atime_only_when_reliable(make):
    files = [fr("C:\\a\\old.bin", 300 * MB, mtime=OLD, atime=OLD),
             fr("C:\\a\\read.bin", 400 * MB, mtime=OLD, atime=NOW - DAY),
             fr("C:\\a\\keep.bin", 500 * MB, mtime=OLD, atime=OLD, safety="keep")]
    reliable = by_id(quick_wins(make(files, atime_reliable=True), NOW, HOME))["untouched_2y"]
    assert (reliable.bytes, reliable.paths) == (300 * MB, ["C:\\a\\old.bin"])
    unreliable = by_id(quick_wins(make(files, atime_reliable=False), NOW, HOME))["untouched_2y"]
    assert unreliable.bytes == 700 * MB


def test_duplicates_counts_all_but_newest(make):
    files = [fr("C:\\a\\x1.iso", 300 * MB, mtime=NOW - 3 * DAY, dup=1),
             fr("C:\\a\\x2.iso", 300 * MB, mtime=NOW - DAY, dup=1),
             fr("C:\\a\\x3.iso", 300 * MB, mtime=NOW - 5 * DAY, dup=1),
             fr("C:\\a\\y1.iso", 400 * MB, mtime=NOW, dup=2),
             fr("C:\\a\\y2.iso", 400 * MB, mtime=NOW - DAY, dup=2),
             fr("C:\\a\\z.iso", 900 * MB)]
    card = by_id(quick_wins(make(files), NOW, HOME))["duplicates"]
    assert (card.kind, card.bytes, card.count, card.filter) == ("filter", 1000 * MB, 3, {"dupes_only": True})


def test_log_folders_outermost_only(make):
    folders = [fo("C:\\logs", 2 * GB, log=int(1.9 * GB)),
               fo("C:\\logs\\sub", GB, log=GB),
               fo("C:\\mixed", 2 * GB, log=GB),
               fo("C:\\small", 100 * MB, log=100 * MB),
               fo("C:\\kept", 2 * GB, log=2 * GB, safety="keep")]
    card = by_id(quick_wins(make(folders=folders), NOW, HOME))["log_folders"]
    assert (card.kind, card.paths, card.bytes) == ("select", ["C:\\logs"], 2 * GB)


def test_old_projects(make):
    folders = [fo("C:\\Users", 9 * GB, newest=OLD, parent=None),
               fo("C:\\Users\\info", 9 * GB, newest=OLD, parent="C:\\Users"),
               fo("C:\\Users\\info\\Documents", 8 * GB, newest=OLD, parent="C:\\Users\\info"),
               fo("C:\\Users\\info\\Documents\\Projekte", 7 * GB, newest=OLD, parent="C:\\Users\\info\\Documents"),
               fo("C:\\Users\\info\\Documents\\Projekte\\Alt", 2 * GB, newest=OLD,
                  parent="C:\\Users\\info\\Documents\\Projekte"),
               fo("C:\\Users\\info\\OneDrive - Firma", 3 * GB, newest=OLD, parent="C:\\Users\\info"),
               fo("C:\\Users\\other", 3 * GB, newest=OLD, parent="C:\\Users"),
               fo("C:\\recent", 5 * GB, newest=NOW, parent=None),
               fo("C:\\tiny", 500 * MB, newest=OLD, parent=None),
               fo("C:\\kept", 5 * GB, newest=OLD, safety="keep", parent=None),
               fo("D:\\", 4 * GB, newest=OLD, parent=None)]
    card = by_id(quick_wins(make(folders=folders), NOW, HOME))["old_projects"]
    assert card.paths == ["C:\\Users\\info\\Documents\\Projekte"]
    assert card.bytes == 7 * GB


def test_old_projects_nested_keeps_outer_and_limits_to_top_20(make):
    folders = [fo("C:\\p", 3 * GB, newest=OLD, parent=None),
               fo("C:\\p\\inner", 2 * GB, newest=OLD, parent="C:\\p")]
    folders += [fo(f"D:\\proj{i:02d}", (i + 4) * GB, newest=OLD, parent=None) for i in range(25)]
    got = by_id(quick_wins(make(folders=folders), NOW, HOME))["old_projects"].paths
    assert len(got) == 20
    assert got[0] == "D:\\proj24"
    assert "C:\\p\\inner" not in got


def test_paths_capped_at_500_but_totals_cover_all(make):
    files = [fr(f"C:\\Users\\info\\Downloads\\f{i}.exe", 300 * MB, safety="safe", reason=_REASON_DOWNLOAD)
             for i in range(MAX_PATHS + 20)]
    card = by_id(quick_wins(make(files), NOW, HOME))["downloads_installers"]
    assert len(card.paths) == MAX_PATHS
    assert card.count == MAX_PATHS + 20
    assert card.bytes == (MAX_PATHS + 20) * 300 * MB
