from diskagent import paths


def test_norm_strips_trailing_separator_and_keeps_drive_root():
    assert paths.norm("C:\\Foo\\Bar\\") == "C:\\Foo\\Bar"
    assert paths.norm("C:/Foo/./Bar") == "C:\\Foo\\Bar"
    assert paths.norm("C:\\") == "C:\\"


def test_key_is_case_insensitive():
    assert paths.key("C:\\Foo\\BAR\\") == "c:\\foo\\bar"


def test_is_within_is_inclusive_case_insensitive_and_component_wise():
    assert paths.is_within("C:\\Foo", "C:\\Foo")
    assert paths.is_within("c:\\users\\X", "C:\\Users")
    assert paths.is_within("C:\\Foo\\a", "C:\\Foo\\")
    assert paths.is_within("C:\\Foo", "C:\\")
    assert paths.is_within("C:\\Foo", "C:\\Fo") is False
    assert paths.is_within("C:\\Fo", "C:\\Foo") is False


def test_extended_drive_unc_and_idempotent():
    assert paths.extended("C:\\a\\b") == "\\\\?\\C:\\a\\b"
    assert paths.extended(r"\\nas\s\x") == r"\\?\UNC\nas\s\x"
    assert paths.extended(paths.extended("C:\\a")) == "\\\\?\\C:\\a"
    assert paths.extended(paths.extended(r"\\nas\s\x")) == r"\\?\UNC\nas\s\x"


def test_top_level_only_drops_duplicates_and_nested_keeps_order():
    assert paths.top_level_only(["C:\\a\\b.txt", "C:\\a", "C:\\A"]) == ["C:\\a"]
    assert paths.top_level_only(["C:\\z", "C:\\a\\b", "C:\\a", "C:\\ab"]) == [
        "C:\\z", "C:\\a", "C:\\ab"]


def test_mirror_path_drive_and_unc():
    assert paths.mirror_path(
        "C:\\Users\\info\\Videos\\x.mp4", r"\\nas\archive\toolbox-cleanup"
    ) == r"\\nas\archive\toolbox-cleanup\C\Users\info\Videos\x.mp4"
    assert paths.mirror_path(r"\\srv\sh\f.txt", "D:\\out") == "D:\\out\\UNC\\srv\\sh\\f.txt"
