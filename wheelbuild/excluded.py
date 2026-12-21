"""Keep three libraries out of the wheels whose licenses limit redistribution.

ParMETIS's license does not allow redistribution without prior approval.
SuperLU_DIST and STRUMPACK are under BSD licenses, but both contain a version
of HSL's MC64, whose header says it may not be passed to a third party without
the prior consent of its authors. No wheel may contain any of the three.
:data:`wheelbuild.superbuild.FEATURE_FLAGS` turns them off, which leaves two
ways for them to come back, one per half of this module.

A build tree restored from a cache, or kept by a developer, may hold a
superbuild configured with one of them. Reconfiguring that one is not enough:
whatever was built against the library keeps its objects and its patched
sources, and the installed library stays in the prefix for the next configure
to find. :func:`discard_stale_build` removes such a superbuild before it is
configured.

And a later Palace or a flag edit could turn one on again. :func:`check_wheel`
reads a finished wheel and refuses one that contains any of them. It looks
inside every file as well as at the names, because the Windows wheel links the
solver stack statically and has no library file to find.

A plain mention is not the library. Palace's JSON schema, help and error
messages name all three, hypre says that its SuperLU_DIST support is off, and
PETSc compiles ``PetscPartitionerView_ParMETIS_ASCII``, ``MatSTRUMPACKSetGPU``
and a message about MC64 either way. The check therefore looks for the names
of the libraries' own functions and for their own messages.

MUMPS has a matching routine of its own (``xMUMPS_MTRANS*``), which is part of
MUMPS and under its CeCILL-C license, so nothing here looks for it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Library:
    """A library no wheel may contain, and how to recognise it."""

    name: str
    #: What its library files are named, in lower case.
    file_stem: str
    #: Byte strings only the library, or something linked to it, contains.
    signatures: tuple[bytes, ...]
    #: Its checkouts under the superbuild's ``extern/``: its own, and those of
    #: libraries that are only there to serve it.
    checkouts: tuple[str, ...]
    #: Glob patterns, relative to the install prefix, for the files it installs
    #: that a later configure could find.
    installed: tuple[str, ...]


LIBRARIES = (
    Library(
        "ParMETIS",
        "parmetis",
        # The prefix of every function in its public interface, and that of its
        # argument-check messages, which a stripped static binary keeps.
        (b"ParMETIS_V3", b"PARMETIS ERROR "),
        ("parmetis",),
        ("include/parmetis.h", "lib*/libparmetis*", "bin/libparmetis*"),
    ),
    Library(
        "SuperLU_DIST",
        "superlu",
        # Its MC64, and the function Palace asks for the version.
        (b"mc64ad_dist", b"superlu_dist_GetVersionNumber"),
        ("superlu_dist",),
        (
            "include/superlu*.h",
            "lib*/libsuperlu*",
            "bin/libsuperlu*",
            "lib*/pkgconfig/superlu*.pc",
        ),
    ),
    Library(
        "STRUMPACK",
        "strumpack",
        # Its C++ namespace as the compilers mangle it, and its MC64.
        (b"9strumpack", b"MC64ad.cpp"),
        ("STRUMPACK", "zfp"),
        (
            "include/Strumpack*",
            "lib*/libstrumpack*",
            "bin/libstrumpack*",
            "lib*/libzfp*",
            "bin/libzfp*",
        ),
    ),
)

#: The name of the notices file inside a wheel.
_NOTICES_NAME = "THIRD-PARTY-NOTICES"


class ExcludedLibraryError(RuntimeError):
    """Raised when a wheel contains a library it may not redistribute."""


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


def _checkouts_in(build_dir: Path, library: Library) -> bool:
    return any(
        (build_dir / "extern" / f"{checkout}{suffix}").exists()
        for checkout in library.checkouts
        for suffix in ("", "-build", "-cmake")
    )


def discard_stale_build(build_dir: Path, install_prefix: Path) -> tuple[str, ...]:
    """Remove a superbuild that was built with an excluded library.

    The whole build directory goes, because MFEM and Palace, and with ParMETIS
    MUMPS too, were configured against the library. Of the prefix only the
    excluded libraries' own files go: the rebuild overwrites the others, and
    MPICH and OpenBLAS, which are installed there too, depend on none of them.
    The prefix is cleaned last, so an interrupted run is noticed by the next.

    Args:
        build_dir: The superbuild's build directory.
        install_prefix: The prefix it installs into.

    Returns:
        The names of the libraries it was built with; empty when there was no
        such build.
    """
    # A set, since lib64 is a symlink to lib in the prefix on Linux.
    installed = {
        library.name: {
            path
            for pattern in library.installed
            for path in install_prefix.glob(pattern)
        }
        for library in LIBRARIES
    }
    names = tuple(
        library.name
        for library in LIBRARIES
        if installed[library.name] or _checkouts_in(build_dir, library)
    )
    if not names:
        return names
    print(
        f"superbuild: {build_dir} was built with {', '.join(names)}; discarding it",
        flush=True,
    )
    if build_dir.exists():
        _remove_tree(build_dir)
    for paths in installed.values():
        for path in paths:
            if path.is_dir() and not path.is_symlink():
                _remove_tree(path)
            else:
                path.unlink(missing_ok=True)
    return names


def findings(wheel: Path) -> list[str]:
    """List every sign of an excluded library in a wheel.

    Args:
        wheel: The wheel to read.

    Returns:
        One line per sign, naming the file; empty when there is none.
    """
    found = []
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            basename = PurePosixPath(name).name
            content = archive.read(name)
            for library in LIBRARIES:
                if library.file_stem in basename.lower():
                    found.append(f"{name}: a {library.name} file")
                found += [
                    f"{name}: contains {signature.decode()!r}, from {library.name}"
                    for signature in library.signatures
                    if signature in content
                ]
                if (
                    basename == _NOTICES_NAME
                    and f"extern/{library.checkouts[0]}".encode() in content
                ):
                    found.append(f"{name}: carries {library.name}'s license")
    return found


def check_wheel(wheel: Path) -> None:
    """Refuse a wheel that contains an excluded library.

    Args:
        wheel: The finished wheel.

    Raises:
        ExcludedLibraryError: If it does.
    """
    found = findings(wheel)
    if found:
        raise ExcludedLibraryError(
            f"{wheel.name} contains a library it may not redistribute:\n  "
            + "\n  ".join(found)
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point: check finished wheels."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheels", type=Path, nargs="+")
    args = parser.parse_args(argv)
    names = ", ".join(library.name for library in LIBRARIES)
    for wheel in args.wheels:
        try:
            check_wheel(wheel)
        except ExcludedLibraryError as error:
            print(f"::error::{error}")
            return 1
        print(f"{wheel.name}: none of {names}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
