"""Check the built Windows MSI and its client before anyone installs them. Stdlib only.

    python3 scripts/ci/check_msi.py tables <Freefall-x.y.z-x64.msi>
    python3 scripts/ci/check_msi.py imports <freefall-windows.exe>

The v0.2.0 MSI installed no launcher (no freefall.cmd, no bin\\freefall-brain.cmd),
no Start menu entry, and showed no setup pages: a progress bar that closed
with no last page, so to a new user the install looked like it had stopped
(public #1440, #1462). Its client also needed the Visual C++ runtime, which a
clean Windows does not have.

`tables` reads the MSI's own database, so it sees what the package ships, not
what the sources say. It fails unless the package has:
  - the launchers, the client, the brain's python.exe and LICENSE.txt, at
    their paths under the install folder;
  - the Start menu entry "Freefall" running freefall.cmd;
  - bin\\ appended to machine PATH without overwriting existing entries,
    and removed when uninstalled;
  - the setup pages (license, progress, a last page naming the folder);
  - the upgrade code of earlier releases and an Upgrade table that identifies
    previous products for removal;
  - removal of the old product inside the transaction, before processing new
    components, so a failed upgrade can roll back to the previous version;
  - no package-authored property, standard action or property-setting custom
    action that disables rollback.
On Windows it reads the MSI through msi.dll; elsewhere through msiinfo
(msitools).

`imports` reads the client's PE import tables and fails when it needs a
Visual C++ runtime DLL (vcruntime, msvcp, ...), which only ships with
Windows as a separately installed redistributable.
"""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

UPGRADE_CODE = "{8CE23E8A-4ACA-422D-93C7-FC73103F1D20}"
# Paths under the install folder, compared without case.
REQUIRED_FILES = (
    "freefall.cmd",
    "freefall-brain.cmd",
    "bin\\freefall-brain.cmd",
    "bin\\freefall-windows.exe",
    "bin\\FreefallBar.exe",
    "brain\\python\\python.exe",
    "LICENSE.txt",
)
# WixUI_Minimal: the license page first, then progress, then the last page.
REQUIRED_DIALOGS = ("WelcomeEulaDlg", "ProgressDlg", "ExitDialog")
# The tables the check reads. Only these are read: others, such as WixUI's
# Binary table, hold streams, which msi.dll will not return as a string.
TABLES = (
    "Directory",
    "Component",
    "File",
    "Shortcut",
    "Environment",
    "Dialog",
    "InstallUISequence",
    "InstallExecuteSequence",
    "CustomAction",
    "Property",
    "Upgrade",
)
VC_RUNTIME = re.compile(r"^(vcruntime\d+(_\d+)?|msvcp\d+(_\w+)?|vccorlib\d+|concrt\d+)\.dll$", re.IGNORECASE)

Table = list[dict[str, str]]


# --- reading the MSI database ------------------------------------------------


def _read_msiinfo(msi: Path) -> dict[str, Table]:
    exe = shutil.which("msiinfo")
    if exe is None:
        raise SystemExit("check_msi: msiinfo not found (install msitools), or run this on Windows")
    names = subprocess.run([exe, "tables", str(msi)], check=True, capture_output=True, text=True).stdout.split()
    tables: dict[str, Table] = {}
    for name in names:
        if name not in TABLES:
            continue
        out = subprocess.run([exe, "export", str(msi), name], check=True, capture_output=True, text=True).stdout
        # Line 1: column names; 2: column types; 3: table name and keys; then rows.
        lines = out.split("\r\n") if "\r\n" in out else out.split("\n")
        columns = lines[0].split("\t")
        tables[name] = [dict(zip(columns, ln.split("\t"))) for ln in lines[3:] if ln]
    return tables


def _read_msidll(msi: Path, dll=None) -> dict[str, Table]:
    """Read TABLES through msi.dll; a test passes a stand-in for the DLL."""
    import ctypes
    from ctypes import wintypes

    handle = wintypes.ULONG
    no_more = 259  # ERROR_NO_MORE_ITEMS
    more_data = 234  # ERROR_MORE_DATA

    def ok(code: int, what: str) -> None:
        if code != 0:
            raise SystemExit(f"check_msi: {what} failed with {code}")

    def text(rec: int, field: int) -> str:
        size = wintypes.DWORD(256)
        buf = ctypes.create_unicode_buffer(size.value)
        code = dll.MsiRecordGetStringW(rec, field, buf, ctypes.byref(size))
        if code == more_data:
            size.value += 1
            buf = ctypes.create_unicode_buffer(size.value)
            code = dll.MsiRecordGetStringW(rec, field, buf, ctypes.byref(size))
        ok(code, "MsiRecordGetStringW")
        return buf.value

    def query(db: int, sql: str) -> list[list[str]]:
        view, rec = handle(), handle()
        ok(dll.MsiDatabaseOpenViewW(db, sql, ctypes.byref(view)), sql)
        try:
            ok(dll.MsiViewExecute(view, 0), sql)
            rows = []
            while True:
                code = dll.MsiViewFetch(view, ctypes.byref(rec))
                if code == no_more:
                    return rows
                ok(code, "MsiViewFetch")
                n = dll.MsiRecordGetFieldCount(rec)
                rows.append([text(rec.value, i) for i in range(1, n + 1)])
                dll.MsiCloseHandle(rec)
        finally:
            dll.MsiCloseHandle(view)

    def columns(db: int, name: str) -> list[str]:
        view, rec = handle(), handle()
        ok(dll.MsiDatabaseOpenViewW(db, f"SELECT * FROM `{name}`", ctypes.byref(view)), name)
        try:
            ok(dll.MsiViewGetColumnInfo(view, 0, ctypes.byref(rec)), "MsiViewGetColumnInfo")  # MSICOLINFO_NAMES
            try:
                return [text(rec.value, i) for i in range(1, dll.MsiRecordGetFieldCount(rec) + 1)]
            finally:
                dll.MsiCloseHandle(rec)
        finally:
            dll.MsiCloseHandle(view)

    if dll is None:  # pragma: no cover - Windows only
        dll = ctypes.WinDLL("msi.dll")
        dll.MsiOpenDatabaseW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(handle)]
        dll.MsiDatabaseOpenViewW.argtypes = [handle, wintypes.LPCWSTR, ctypes.POINTER(handle)]
        dll.MsiRecordGetStringW.argtypes = [handle, wintypes.UINT, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    db = handle()
    ok(dll.MsiOpenDatabaseW(str(msi), None, ctypes.byref(db)), f"MsiOpenDatabaseW {msi}")  # read only
    try:
        names = [r[0] for r in query(db.value, "SELECT `Name` FROM `_Tables`") if r[0] in TABLES]
        return {n: [dict(zip(columns(db.value, n), r)) for r in query(db.value, f"SELECT * FROM `{n}`")] for n in names}
    finally:
        dll.MsiCloseHandle(db)


def read_tables(msi: Path) -> dict[str, Table]:
    return _read_msidll(msi) if sys.platform == "win32" else _read_msiinfo(msi)


# --- what the tables must hold ----------------------------------------------


def _long(name: str) -> str:
    """The long name of a FileName or DefaultDir value ("short|long" or "long")."""
    return name.split("|")[-1]


def install_paths(tables: dict[str, Table]) -> dict[str, str]:
    """File key -> its path under INSTALLFOLDER (empty when not under it)."""
    dirs = {d["Directory"]: d for d in tables.get("Directory", [])}

    def path(key: str, seen: tuple[str, ...] = ()) -> str | None:
        if key == "INSTALLFOLDER":
            return ""
        d = dirs.get(key)
        if d is None or key in seen or not d.get("Directory_Parent"):
            return None
        parent = path(d["Directory_Parent"], seen + (key,))
        if parent is None:
            return None
        # DefaultDir is "target" or "target:source"; "." adds no folder.
        name = _long(d["DefaultDir"].split(":")[0])
        return parent if name == "." else f"{parent}\\{name}" if parent else name

    comps = {c["Component"]: c["Directory_"] for c in tables.get("Component", [])}
    found = {}
    for f in tables.get("File", []):
        base = path(comps.get(f["Component_"], ""))
        if base is not None:
            found[f["File"]] = f"{base}\\{_long(f['FileName'])}" if base else _long(f["FileName"])
    return found


def problems(tables: dict[str, Table]) -> list[str]:
    out = []
    paths = install_paths(tables)
    shipped = {p.lower(): key for key, p in paths.items()}
    for want in REQUIRED_FILES:
        if want.lower() not in shipped:
            out.append(f"File table: no {want} in the install folder")

    if "Shortcut" not in tables:
        out.append("no Shortcut table: no Start menu entry")
    else:
        launcher = shipped.get("freefall.cmd")
        targets = {"[installfolder]freefall.cmd"} | ({f"[#{launcher}]".lower()} if launcher else set())
        entry = [
            s
            for s in tables["Shortcut"]
            if s.get("Directory_") == "ProgramMenuFolder"
            and _long(s.get("Name", "")) == "Freefall"
            and s.get("Target", "").lower() in targets
        ]
        if not entry:
            out.append("Shortcut table: no Start menu entry Freefall running freefall.cmd")

    # Match the authored per-machine append, not just a substring. A PATH
    # value without [~] replaces existing entries; missing '*' or '-' writes
    # the user environment or leaves the entry behind on uninstall. Validate
    # every PATH row so a correct append cannot mask an unsafe second row.
    path_rows = []
    for row in tables.get("Environment", []):
        match = re.fullmatch(r"([=+!*-]*)PATH", row.get("Name", ""), re.IGNORECASE)
        if match:
            path_rows.append((sorted(match[1]), row.get("Value", "")))
    if path_rows != [(sorted("=-*"), "[~];[INSTALLFOLDER]bin")]:
        out.append("Environment table: bin\\ is not safely appended to machine PATH and removed on uninstall")

    dialogs = {d["Dialog"] for d in tables.get("Dialog", [])}
    shown = {a["Action"] for a in tables.get("InstallUISequence", [])}
    for name in REQUIRED_DIALOGS:
        if name not in dialogs or name not in shown:
            out.append(
                f"no setup page {name} (Dialog and InstallUISequence tables): the installer closes with no last page"
            )
    if not any(
        c.get("Source") == "WIXUI_EXITDIALOGOPTIONALTEXT" and "[INSTALLFOLDER]" in c.get("Target", "")
        for c in tables.get("CustomAction", [])
    ):
        out.append("the last page does not say where Freefall went (WIXUI_EXITDIALOGOPTIONALTEXT)")

    props = {p["Property"]: p["Value"] for p in tables.get("Property", [])}
    if props.get("UpgradeCode", "").upper() != UPGRADE_CODE:
        out.append(f"UpgradeCode is {props.get('UpgradeCode')!r}, expected {UPGRADE_CODE}: it would not upgrade 0.2.0")
    # UpgradeCode alone does not detect or remove previous products. WiX's
    # MajorUpgrade must author a removing row, with a secure public property
    # carrying related product codes across the UI/execute boundary. A
    # detect-only downgrade-blocking row is not a substitute. Remove must
    # be empty (all features), and a failure removing the old product must
    # not be ignored. This checks row shape, not version/language coverage.
    secure = props.get("SecureCustomProperties", "").split(";")
    removing = False
    for row in tables.get("Upgrade", []):
        if row.get("UpgradeCode", "").upper() != UPGRADE_CODE:
            continue
        try:
            attributes = int(row.get("Attributes", ""))
        except (TypeError, ValueError):
            out.append("Upgrade table: malformed Attributes for the Freefall UpgradeCode")
            continue
        if attributes & 0x2:  # msidbUpgradeAttributesOnlyDetect
            continue
        if attributes & 0x4:  # msidbUpgradeAttributesIgnoreRemoveFailure
            out.append("Upgrade table: previous product removal failure must not be ignored")
            continue
        prop = row.get("ActionProperty", "")
        if (
            attributes >= 0
            and not row.get("Remove")
            and re.fullmatch(r"[A-Z_][A-Z0-9_.]*", prop)
            and prop in secure
        ):
            removing = True
    if not removing:
        out.append("Upgrade table: no full removing row with a secure public ActionProperty for the Freefall UpgradeCode")
    # MajorUpgrade's default schedules removal before InstallInitialize.
    # An early removal within the transaction is rollback-capable, without
    # requiring the component reference-count rules of a late removal.
    required = ("InstallInitialize", "RemoveExistingProducts", "ProcessComponents", "InstallFinalize")
    sequence = tables.get("InstallExecuteSequence", [])
    try:
        ordered = []
        for name in required:
            matches = [row for row in sequence if row.get("Action") == name]
            if len(matches) != 1:
                raise ValueError()
            ordered.append(int(matches[0].get("Sequence", "")))
        transactional = 0 < ordered[0] < ordered[1] < ordered[2] < ordered[3]
    except (TypeError, ValueError):
        transactional = False
    if not transactional:
        out.append("InstallExecuteSequence: previous version removal is not early within the rollback transaction")
    # FindRelatedProducts must also be in the execute sequence for silent
    # installations (the UI sequence may not run).
    try:
        matches = [row for row in sequence if row.get("Action") == "FindRelatedProducts"]
        detected = len(matches) == 1 and 0 < int(matches[0].get("Sequence", "")) < ordered[1]
    except (IndexError, TypeError, ValueError):
        detected = False
    if not detected:
        out.append("InstallExecuteSequence: FindRelatedProducts must precede RemoveExistingProducts")
    # Correct sequencing alone is insufficient: these authored settings can
    # turn rollback off. This package never needs to set DISABLEROLLBACK or
    # schedule DisableRollback, so reject them without guessing conditions or
    # formatted property values. Machine policy/command-line overrides and
    # arbitrary custom-action code are outside this static package check.
    if "DISABLEROLLBACK" in props:
        out.append("Property table: DISABLEROLLBACK must not be authored for rollback-safe upgrades")
    for table in ("InstallUISequence", "InstallExecuteSequence"):
        if any(row.get("Action") == "DisableRollback" for row in tables.get(table, [])):
            out.append(f"{table}: DisableRollback must not be scheduled for rollback-safe upgrades")
    for action in tables.get("CustomAction", []):
        if action.get("Source") != "DISABLEROLLBACK":
            continue
        try:
            # Type 51 sets the property named in Source; high bits are options.
            sets_property = (int(action.get("Type", "")) & 0x3F) == 51
        except (TypeError, ValueError):
            sets_property = True  # malformed type: cannot rule out a setter
        if sets_property:
            out.append("CustomAction table: DISABLEROLLBACK must not be set for rollback-safe upgrades")
    return out


# --- what the client imports --------------------------------------------------


def pe_imports(data: bytes) -> list[str]:
    """DLL names in a PE file's import and delay-load import tables."""
    if data[:2] != b"MZ":
        raise ValueError("not a PE file (no MZ header)")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe : pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file (no PE signature)")
    nsec, opt_size = struct.unpack_from("<H", data, pe + 6)[0], struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    dd = opt + {0x10B: 96, 0x20B: 112}[magic]
    sections = []
    for i in range(nsec):
        s = opt + opt_size + 40 * i
        vsize, va, rsize, raw = struct.unpack_from("<IIII", data, s + 8)
        sections.append((va, max(vsize, rsize), raw))

    def off(rva: int) -> int:
        for va, size, raw in sections:
            if va <= rva < va + size:
                return rva - va + raw
        raise ValueError(f"RVA {rva:#x} is in no section")

    def cstr(rva: int) -> str:
        o = off(rva)
        return data[o : data.index(b"\0", o)].decode("ascii")

    names = []
    # (directory index, descriptor size, offset of the name RVA in it)
    for index, size, name_at in ((1, 20, 12), (13, 32, 4)):
        rva, length = struct.unpack_from("<II", data, dd + 8 * index)
        if not rva or not length:
            continue
        o = off(rva)
        while True:
            desc = data[o : o + size]
            if len(desc) < size or not any(desc):
                break
            names.append(cstr(struct.unpack_from("<I", desc, name_at)[0]))
            o += size
    return names


def runtime_imports(data: bytes) -> list[str]:
    return [n for n in pe_imports(data) if VC_RUNTIME.match(n)]


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("tables", "imports"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    target = Path(argv[2])
    if argv[1] == "tables":
        found = problems(read_tables(target))
        what = f"{target.name}: the package"
    else:
        found = [f"needs {n}, which a clean Windows does not have" for n in runtime_imports(target.read_bytes())]
        what = f"{target.name}: the client"
    for p in found:
        print(f"{what}: {p}", file=sys.stderr)
    if not found:
        print(f"{what} is complete" if argv[1] == "tables" else f"{what} needs no Visual C++ runtime DLL")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
