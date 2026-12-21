"""Keep ParMETIS out of the wheels.

ParMETIS's license does not allow redistribution without prior approval, so no
wheel may contain it. Palace 0.20.0 made it optional and
:data:`wheelbuild.superbuild.FEATURE_FLAGS` turns it off, which leaves two ways
for it to come back, one per half of this module.

A build tree restored from a cache, or kept by a developer, may hold a
superbuild configured with ParMETIS. Reconfiguring that one is not enough: the
solvers built against ParMETIS keep their objects and their patched sources,
and the installed library stays in the prefix for the next configure to find.
:func:`discard_stale_build` removes such a superbuild before it is configured.

And a later Palace or a flag edit could turn it on again. :func:`check_wheel`
reads a finished wheel and refuses one that contains ParMETIS. It looks inside
every file as well as at the names, because the Windows wheel links the solver
stack statically and has no library file to find.

A plain mention is not the library. Palace's JSON schema and help name ParMETIS
as an option value, STRUMPACK and MUMPS name it in their messages, and PETSc
compiles an empty ``PetscPartitionerView_ParMETIS_ASCII`` either way. The check
therefore looks for ParMETIS's own functions and error messages.
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

#: Byte strings only ParMETIS, or something linked to it, contains: the prefix
#: of every function in its public interface, and that of its argument-check
#: messages. The second is what a stripped, statically linked binary keeps.
SIGNATURES = (b"ParMETIS_V3", b"PARMETIS ERROR ")

#: The checkout whose license file the notices would carry if the superbuild
#: had fetched ParMETIS.
NOTICES_CHECKOUT = b"extern/parmetis"

#: The name of the notices file inside a wheel.
_NOTICES_NAME = "THIRD-PARTY-NOTICES"

#: Where a superbuild that used ParMETIS left traces, in its build directory
#: and in its install prefix.
_BUILD_TRACES = ("extern/parmetis", "extern/parmetis-build", "extern/parmetis-cmake")
_PREFIX_TRACES = (
    "include/parmetis.h",
    "lib/libparmetis*",
    "lib64/libparmetis*",
    "bin/libparmetis*",
)


class ParmetisFoundError(RuntimeError):
    """Raised when a wheel contains ParMETIS."""


def _remove_tree(path: Path) -> None:
    """Delete a directory, including read-only files.

    Windows refuses to delete a read-only file, and git marks its object files
    read-only in every checkout the superbuild makes.
    """
    for directory, _subdirectories, names in os.walk(path):
        for name in names:
            file = Path(directory, name)
            if not file.is_symlink() and not os.access(file, os.W_OK):
                file.chmod(file.stat().st_mode | stat.S_IWRITE)
    shutil.rmtree(path)


def discard_stale_build(build_dir: Path, install_prefix: Path) -> bool:
    """Remove a superbuild that was built with ParMETIS.

    The whole build directory goes, because MUMPS, SuperLU_DIST, STRUMPACK,
    MFEM and Palace were all configured against ParMETIS. Of the prefix only
    ParMETIS's own files go: the rebuild overwrites the others, and MPICH and
    OpenBLAS, which are installed there too, do not depend on ParMETIS. The
    prefix is cleaned last, so an interrupted run is noticed by the next one.

    Args:
        build_dir: The superbuild's build directory.
        install_prefix: The prefix it installs into.

    Returns:
        Whether there was such a build.
    """
    installed = [
        path for pattern in _PREFIX_TRACES for path in install_prefix.glob(pattern)
    ]
    if not installed and not any((build_dir / name).exists() for name in _BUILD_TRACES):
        return False
    print(f"superbuild: {build_dir} was built with ParMETIS; discarding it", flush=True)
    if build_dir.exists():
        _remove_tree(build_dir)
    for path in installed:
        path.unlink(missing_ok=True)
    return True


def findings(wheel: Path) -> list[str]:
    """List every sign of ParMETIS in a wheel.

    Args:
        wheel: The wheel to read.

    Returns:
        One line per sign, naming the file; empty when there is none.
    """
    found = []
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if "parmetis" in PurePosixPath(name).name.lower():
                found.append(f"{name}: a ParMETIS file")
            content = archive.read(name)
            found += [
                f"{name}: contains {signature.decode()!r}"
                for signature in SIGNATURES
                if signature in content
            ]
            if (
                PurePosixPath(name).name == _NOTICES_NAME
                and NOTICES_CHECKOUT in content
            ):
                found.append(f"{name}: carries ParMETIS's license")
    return found


def check_wheel(wheel: Path) -> None:
    """Refuse a wheel that contains ParMETIS.

    Args:
        wheel: The finished wheel.

    Raises:
        ParmetisFoundError: If it does.
    """
    found = findings(wheel)
    if found:
        raise ParmetisFoundError(
            f"{wheel.name} contains ParMETIS, whose license does not allow "
            "redistribution:\n  " + "\n  ".join(found)
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point: check finished wheels."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheels", type=Path, nargs="+")
    args = parser.parse_args(argv)
    for wheel in args.wheels:
        try:
            check_wheel(wheel)
        except ParmetisFoundError as error:
            print(f"::error::{error}")
            return 1
        print(f"{wheel.name}: no ParMETIS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
