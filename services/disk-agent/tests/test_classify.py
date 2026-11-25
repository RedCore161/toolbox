import pytest

from diskagent.classify import Rules, Safety, file_type, is_precompressed

NOW = 1_800_000_000.0
DAY = 86400.0


@pytest.fixture
def rules():
    return Rules(["C:\\"], ["C:\\work\\toolbox", "D:\\data\\agent"])


def test_file_type_by_extension_case_insensitive():
    assert file_type("Mail.PST") == "mail"
    assert file_type("a.mkv") == "video"
    assert file_type("a.vhdx") == "disk_image"
    assert file_type("a.safetensors") == "ai_model"
    assert file_type("a.etl") == "log"
    assert file_type("a.unknown") == "other"
    assert file_type("noext") == "other"


def test_is_precompressed():
    assert is_precompressed("film.MKV")
    assert is_precompressed("a.zip") and is_precompressed("a.msi") and is_precompressed("a.iso")
    assert is_precompressed("a.JPG") and is_precompressed("a.flac")
    assert not is_precompressed("a.wav") and not is_precompressed("a.log")
    assert not is_precompressed("a.vhdx")


@pytest.mark.parametrize("path", [
    "C:\\Windows\\x.dll", "c:\\program files\\a\\b.exe", "C:\\Program Files (x86)\\a",
    "C:\\ProgramData\\a", "C:\\$Recycle.Bin\\S-1\\x", "C:\\System Volume Information\\x",
    "C:\\Recovery\\x", "C:\\$WinREAgent\\x", "C:\\$Windows.~BT\\x", "C:\\$Windows.~WS\\x",
])
def test_system_folders_keep(rules, path):
    assert rules.classify_file(path, NOW, NOW) == Safety("keep", "Windows system folder")


def test_system_folder_rule_applies_to_every_scan_root_drive():
    r = Rules(["C:\\", "E:\\"], [])
    assert r.classify_file("E:\\Windows\\x", NOW, NOW).tag == "keep"
    assert r.classify_file("F:\\Windows\\x", NOW, NOW).tag == "check"


@pytest.mark.parametrize("name", ["pagefile.sys", "HIBERFIL.SYS", "swapfile.sys", "DumpStack.log.tmp"])
def test_root_system_files_keep(rules, name):
    assert rules.classify_file("C:\\" + name, NOW, NOW) == Safety("keep", "Windows system file")
    assert rules.classify_file("C:\\other\\" + name, NOW, NOW).tag != "keep"


def test_docker_vhdx_keep(rules):
    p = "C:\\Users\\info\\AppData\\Local\\Docker\\wsl\\disk\\docker_data.vhdx"
    assert rules.classify_file(p, NOW, NOW) == Safety("keep", "Docker / WSL disk (see quick wins)")
    p2 = "C:\\Users\\info\\AppData\\Local\\Packages\\Canonical\\LocalState\\ext4.vhdx"
    assert rules.classify_file(p2, NOW, NOW).tag == "keep"
    assert rules.classify_file("C:\\Users\\info\\vm\\a.vhdx", NOW, NOW).tag == "check"


def test_protected_paths_keep(rules):
    assert rules.classify_file("C:\\work\\toolbox\\a.mp4", NOW, NOW) == Safety("keep", "Used by the toolbox itself")
    assert rules.classify_file("d:\\DATA\\agent\\x.db", NOW, NOW).reason == "Used by the toolbox itself"
    assert rules.classify_folder("C:\\work\\toolbox") == Safety("keep", "Used by the toolbox itself")
    assert rules.classify_file("C:\\work\\toolbox2\\a.mp4", NOW, NOW).tag == "check"


def test_downloads_age_threshold(rules):
    p = "C:\\Users\\info\\Downloads\\win.iso"
    reason = "Installer or download older than 30 days"
    assert rules.classify_file(p, NOW - 31 * DAY, NOW) == Safety("safe", reason)
    assert rules.classify_file(p, NOW - 29 * DAY, NOW) == Safety("check", "")
    deep = "C:\\Users\\Any Name\\Downloads\\sub\\deeper\\setup.EXE"
    assert rules.classify_file(deep, NOW - 40 * DAY, NOW).tag == "safe"
    assert rules.classify_file("C:\\Users\\info\\Downloads\\a.zip", NOW - 40 * DAY, NOW).tag == "safe"


def test_downloads_only_for_matching_types_and_location(rules):
    old = NOW - 40 * DAY
    assert rules.classify_file("C:\\Users\\info\\Downloads\\a.mp4", old, NOW).tag == "check"
    assert rules.classify_file("C:\\Users\\info\\Documents\\a.iso", old, NOW).tag == "check"
    assert rules.classify_file("C:\\Downloads\\a.iso", old, NOW).tag == "check"


def test_dmp_and_temp_safe(rules):
    assert rules.classify_file("C:\\x\\a.DMP", NOW, NOW) == Safety("safe", "Crash dump")
    t = "C:\\Users\\info\\AppData\\Local\\Temp\\x\\a.bin"
    assert rules.classify_file(t, NOW, NOW) == Safety("safe", "Temporary files")
    assert rules.classify_file("C:\\Temp\\a.bin", NOW, NOW) == Safety("safe", "Temporary files")
    assert rules.classify_file("C:\\Temporary\\a.bin", NOW, NOW).tag == "check"


def test_keep_beats_safe(rules):
    assert rules.classify_file("C:\\Windows\\Temp\\a.dmp", NOW, NOW).tag == "keep"
    assert rules.classify_file("C:\\work\\toolbox\\a.dmp", NOW, NOW).tag == "keep"


def test_default_check(rules):
    assert rules.classify_file("C:\\Users\\info\\Videos\\x.mp4", NOW, NOW) == Safety("check", "")
    assert rules.classify_folder("C:\\Users\\info\\Videos") == Safety("check", "")


def test_classify_folder_system(rules):
    assert rules.classify_folder("C:\\Windows") == Safety("keep", "Windows system folder")
    assert rules.classify_folder("C:\\Windows\\System32").tag == "keep"
