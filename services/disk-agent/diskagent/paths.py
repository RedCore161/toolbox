"""Windows path helpers: normalisation, containment, long-path and mirror paths."""
import ntpath

_EXT_PREFIX = "\\\\?\\"


def norm(p: str) -> str:
    """normpath without a trailing separator (except for a drive root like C:\\)."""
    n = ntpath.normpath(p)
    if len(n) > 1 and n.endswith("\\") and not n.endswith(":\\"):
        n = n.rstrip("\\")
    return n


def key(p: str) -> str:
    return norm(p).casefold()


def is_within(p: str, parent: str) -> bool:
    """True if p equals parent or lies below it (case-insensitive, component-wise)."""
    kp, kparent = key(p), key(parent)
    if kp == kparent:
        return True
    prefix = kparent if kparent.endswith("\\") else kparent + "\\"
    return kp.startswith(prefix)


def extended(p: str) -> str:
    """Return the \\\\?\\ long-path form of p. Idempotent."""
    if p.startswith(_EXT_PREFIX):
        return p
    n = norm(p)
    if n.startswith("\\\\"):
        return _EXT_PREFIX + "UNC\\" + n[2:]
    return _EXT_PREFIX + n


def top_level_only(paths: list[str]) -> list[str]:
    """Drop duplicates and paths inside another selected path; keep input order."""
    result: list[str] = []
    seen: set[str] = set()
    keys = [key(p) for p in paths]
    for p, k in zip(paths, keys):
        if k in seen:
            continue
        if any(other != k and is_within(k, other) for other in keys):
            continue
        seen.add(k)
        result.append(p)
    return result


def mirror_path(src: str, dest_root: str) -> str:
    """C:\\a\\b under dest -> dest\\C\\a\\b; UNC \\\\h\\s\\x -> dest\\UNC\\h\\s\\x."""
    n = norm(src)
    if n.startswith("\\\\"):
        rel = "UNC\\" + n[2:]
    else:
        drive, rest = ntpath.splitdrive(n)
        rel = drive.rstrip(":") + rest
    return ntpath.join(dest_root, rel)
