"""Drive Palace's CMake superbuild with the feature set the spec pins.

The flag set is deliberately maximal: packaging concerns never trim a solver
feature. The exceptions are ParMETIS, SuperLU_DIST and STRUMPACK, which the
wheel may not redistribute; see :mod:`wheelbuild.excluded`. Every
``PALACE_WITH_*`` cache option the release defines is named here, including the
ones set to their upstream default, so a default that changes upstream cannot
quietly change what the wheel ships.

MPI comes from the MPICH built by :mod:`wheelbuild.mpich`, which is the same
MPICH the wheel vendors, so the solver runs against exactly what it was
compiled against.

Windows is a separate arm rather than a variation of the other two: MS-MPI
comes from MSYS2's ``mingw-w64-msmpi`` instead of a prefix, the stack links
statically, the generator is named, and the carried patches of
:mod:`wheelbuild.patches` go in around the configure. Its argument vector and
its run are built by functions of their own, so nothing on the Linux and macOS
path changes by a byte.
"""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
import time
from collections.abc import MutableMapping, Sequence
from pathlib import Path

from wheelbuild import excluded, mpich, patches
from wheelbuild._process import check_call

#: Palace feature flags, in spec order. Never trimmed for packaging reasons,
#: apart from the libraries of :mod:`wheelbuild.excluded`.
FEATURE_FLAGS = (
    "-DCMAKE_BUILD_TYPE=Release",
    "-DBUILD_SHARED_LIBS=ON",
    "-DPALACE_WITH_CUDA=OFF",
    "-DPALACE_WITH_HIP=OFF",
    # MAGMA, GPU-aware MPI and cuDSS are GPU-only; upstream forces MAGMA off
    # without CUDA or HIP, and this says so rather than relying on it.
    "-DPALACE_WITH_MAGMA=OFF",
    "-DPALACE_WITH_GPU_AWARE_MPI=OFF",
    "-DPALACE_WITH_CUDSS=OFF",
    # Enzyme only derives manufactured sources for two unit-test files, and
    # needs an LLVM and Clang plugin that no platform's build has; the
    # analytic form of those tests still runs.
    "-DPALACE_WITH_ENZYME=OFF",
    "-DPALACE_WITH_64BIT_INT=OFF",
    # ILP64 BLAS/LAPACK, which upstream marks experimental.
    "-DPALACE_WITH_64BIT_BLAS_INT=OFF",
    "-DPALACE_WITH_OPENMP=ON",
    # Its license does not allow redistribution without prior approval, so the
    # wheels cannot ship it; see wheelbuild.excluded. METIS (Apache-2.0) orders
    # for MUMPS instead, and Palace falls back to it, with a warning, when a
    # configuration asks for "ColumnOrdering": "ParMETIS".
    "-DPALACE_WITH_PARMETIS=OFF",
    # Both contain HSL's MC64, which may not be passed on without its authors'
    # consent; see wheelbuild.excluded. That leaves MUMPS as the sparse direct
    # solver, and so as what "Default" means for frequency-domain problems.
    "-DPALACE_WITH_SUPERLU=OFF",
    "-DPALACE_WITH_STRUMPACK=OFF",
    # Options of STRUMPACK's, which mean nothing without it.
    "-DPALACE_WITH_STRUMPACK_BUTTERFLYPACK=OFF",
    "-DPALACE_WITH_STRUMPACK_ZFP=OFF",
    "-DPALACE_WITH_MUMPS=ON",
    "-DPALACE_WITH_SLEPC=ON",
    "-DPALACE_WITH_ARPACK=ON",
    "-DPALACE_WITH_LIBXSMM=ON",
    "-DPALACE_WITH_GSLIB=ON",
    # Drives the transient solver. On by default upstream since 0.17.0,
    # and named here because the wheel ships the libraries either way.
    "-DPALACE_WITH_SUNDIALS=ON",
    # Palace 0.20.0 refuses to build its unit tests without it, and the
    # upstream test gate runs them. The shipped MFEM then throws where it used
    # to call MPI_Abort: nothing catches it, so an MFEM error ends the run by
    # std::terminate (SIGABRT) instead of exit 1, with the same message.
    "-DPALACE_MFEM_USE_EXCEPTIONS=ON",
)


#: Palace's own CMake build tree, inside the superbuild's.
PALACE_BUILD_DIR = "palace-build"

#: Seconds to wait after each failed configure before the next attempt; see
#: :func:`configure_with_retries`.
CONFIGURE_RETRY_DELAYS = (60, 300)

#: Compiler-flag variables the superbuild must not inherit from the caller's
#: environment. CMake seeds ``CMAKE_<LANG>_FLAGS`` from them, but the one that
#: breaks the build is libCEED: Palace drives its Makefile with ``OPT=...``, and
#: that Makefile takes an inherited ``CFLAGS`` *instead of* the flags it builds
#: from ``OPT``, which carry ``-fPIC``. A ``CFLAGS=-g0`` in the environment
#: (Modal's image sets one) is enough for libCEED to fail to link with
#: ``relocation R_X86_64_32 ... recompile with -fPIC``. Any flag the wheel is
#: compiled with belongs on the configure line :func:`cmake_arguments` builds,
#: in a file the build cache key covers, rather than in an environment nothing
#: records.
INHERITED_FLAG_VARIABLES = ("CFLAGS", "CXXFLAGS", "FFLAGS")


#: The generator on Windows. Palace drives libCEED, GSLIB and LIBXSMM with
#: ``${CMAKE_MAKE_PROGRAM} VAR=value install``, which needs GNU make and a
#: POSIX shell, so it is MSYS2's make rather than anything native. The driver
#: also exports it as ``CMAKE_GENERATOR``, because several sub-projects are
#: configured by a bare ``${CMAKE_COMMAND} <SOURCE_DIR>`` that would otherwise
#: take CMake's Windows default, NMake.
WINDOWS_GENERATOR = "MSYS Makefiles"

#: Written into the build directory on Windows and passed as
#: ``CMAKE_PROJECT_INCLUDE``; see :data:`wheelbuild.patches.PROJECT_INCLUDE`.
WINDOWS_PROJECT_INCLUDE = "carried-patch-steps.cmake"

#: Every PE the Windows build links leaves out its link time. MinGW-w64's ld
#: otherwise stamps it into the COFF header (which moves the optional header's
#: checksum with it) and, in a DLL, into the export directory, so two links of
#: the same objects give different bytes. The upstream test gate and the wheel
#: regression run are both skipped on a fingerprint of the binaries' bytes, and
#: a timestamp makes every relink a miss.
WINDOWS_LINK_FLAGS = "-Wl,--no-insert-timestamp"


def windows_feature_flags() -> tuple[str, ...]:
    """:data:`FEATURE_FLAGS` with the one change Windows makes: a static stack.

    Windows has no RPATH, and several dependencies install their DLLs in the
    wrong place or produce no import library, so everything links into
    ``palace.exe`` and only the GCC runtimes, OpenBLAS, MS-MPI and the two
    libraries Palace forces shared (libCEED, LIBXSMM) ship as DLLs. No feature
    is trimmed.
    """
    return tuple(
        "-DBUILD_SHARED_LIBS=OFF" if flag == "-DBUILD_SHARED_LIBS=ON" else flag
        for flag in FEATURE_FLAGS
    )


def mpi_home(prefix: Path) -> Path:
    """Validate the MPICH install Palace is compiled against.

    Palace needs Fortran MPI (MUMPS and ARPACK are Fortran), which
    the PyPI ``mpich`` wheel does not provide, so this is the MPICH built by
    :mod:`wheelbuild.mpich` and later vendored into the wheel.

    Args:
        prefix: MPICH install prefix.

    Returns:
        The validated prefix.

    Raises:
        FileNotFoundError: If the install lacks anything the build needs.
    """
    return mpich.validate(prefix)


#: Fortran flags for every sub-project on macOS, for MUMPS. Apple's linker
#: gives each dylib its own copy of a Fortran COMMON block where ELF merges
#: them, so libmumps_common's ``MPI_IN_PLACE`` (in MPICH's ``mpif.h`` COMMON)
#: is not the sentinel libmpifort compares against. MPICH then reads it as an
#: ordinary send buffer: ``MUMPS_SOL_RHSMAPINFO`` filled its rank map from the
#: memory after it, and every complex solve with a distributed right-hand side,
#: which Palace 0.20.0 does, ended in a segfault in
#: ``ZMUMPS_SCATTER_DIST_RHS``. MUMPS guards every ``MPI_IN_PLACE`` with this
#: macro and has a separate-buffer branch for each. No other sub-project reads
#: it.
DARWIN_FORTRAN_FLAGS = "-DAVOID_MPI_IN_PLACE"


def cmake_arguments(
    *,
    source_dir: Path,
    install_prefix: Path,
    mpi_home: Path,
    compile_flags: str | None = None,
    system: str | None = None,
) -> list[str]:
    """Build the CMake configure command for the superbuild.

    Args:
        source_dir: Palace source tree (the superbuild's top-level CMake dir).
        install_prefix: Where the built Palace tree is installed.
        mpi_home: MPICH install prefix to compile against.
        compile_flags: C, C++ and Fortran flags for every sub-project, added
            to the ``Release`` ones. ``None``, the baseline wheel, sets none.
            Palace forwards them to each dependency it builds except METIS,
            whose C flags it replaces with the OpenMP ones.
        system: ``platform.system()`` value; defaults to the running platform.

    Returns:
        The full ``cmake`` argument vector, source directory last.
    """
    arguments = [
        "cmake",
        f"-DCMAKE_INSTALL_PREFIX={install_prefix}",
        f"-DCMAKE_PREFIX_PATH={mpi_home}",
        f"-DMPI_HOME={mpi_home}",
        *FEATURE_FLAGS,
    ]
    darwin = (system or platform.system()) == "Darwin"
    flags = dict.fromkeys(("C", "CXX", "Fortran"), compile_flags)
    if darwin:
        flags["Fortran"] = " ".join(filter(None, (compile_flags, DARWIN_FORTRAN_FLAGS)))
    arguments += [
        f"-DCMAKE_{language}_FLAGS={value}"
        for language, value in flags.items()
        if value is not None
    ]
    if darwin:
        # Palace links some libraries by bare package name, and Apple's linker
        # searches no path that reaches the shared install prefix. Seen with
        # STRUMPACK's companions, which the wheels no longer build:
        # palace/CMakeLists.txt emits a plain `-lzfp`, and libpalace.dylib died
        # with `ld: library 'zfp' not found` though libzfp.dylib was in that
        # very prefix. Same family as the lib64/lib mismatch wheelbuild.prefix
        # papers over.
        library_dir = f"-L{install_prefix / 'lib'}"
        arguments += [
            f"-DCMAKE_EXE_LINKER_FLAGS={library_dir}",
            f"-DCMAKE_SHARED_LINKER_FLAGS={library_dir}",
        ]
    arguments.append(str(source_dir))
    return arguments


def windows_cmake_arguments(
    *,
    source_dir: Path,
    install_prefix: Path,
    project_include: Path,
) -> list[str]:
    """Build the CMake configure command for the superbuild on Windows.

    Paths are written with forward slashes (``D:/b/install``): CMake and the
    MSYS2 tools both read that form, where a backslash is an escape to one and
    a separator to the other.

    No ``MPI_HOME``: MS-MPI's headers, import library and the ``libmsmpifec``
    gfortran bridge come from MSYS2's ``mingw-w64-msmpi``, and FindMPI finds
    them on its own once ``scripts/build-windows.sh`` has removed the package's
    compiler wrappers. The prefix is still searched first, for OpenBLAS.

    Args:
        source_dir: Palace source tree (the superbuild's top-level CMake dir).
        install_prefix: Where the built Palace tree is installed.
        project_include: The file :func:`run_windows` writes, giving every
            ExternalProject a ``<name>-patch`` step target.

    Returns:
        The full ``cmake`` argument vector, source directory last.
    """
    prefix = install_prefix.as_posix()
    # The Darwin flags, for the Darwin reason: Palace may link a library by
    # bare name, and MinGW's ld searches no path that reaches the prefix
    # either. The superbuild hands both to every CMake
    # sub-project and to Palace, and libCEED's and GSLIB's makes take the
    # executable flags as their LDFLAGS, so WINDOWS_LINK_FLAGS reaches every
    # link but LIBXSMM's; see run_windows for that one.
    linker_flags = f"-L{prefix}/lib {WINDOWS_LINK_FLAGS}"
    arguments = [
        "cmake",
        "-G",
        WINDOWS_GENERATOR,
        f"-DCMAKE_INSTALL_PREFIX={prefix}",
        f"-DCMAKE_PREFIX_PATH={prefix}",
        *windows_feature_flags(),
        f"-DCMAKE_PROJECT_INCLUDE={project_include.as_posix()}",
        f"-DCMAKE_EXE_LINKER_FLAGS={linker_flags}",
        f"-DCMAKE_SHARED_LINKER_FLAGS={linker_flags}",
    ]
    arguments.append(source_dir.as_posix())
    return arguments


def build_rpath_command(
    *,
    build_dir: Path,
    install_prefix: Path,
    system: str | None = None,
) -> list[str] | None:
    """Return the command that gives Palace's build tree an rpath, if it lacks one.

    Darwin only. Catch2 lists the tests by running the freshly linked
    ``palace-unit-tests``, and without a build rpath to the prefix that binary
    cannot load ``@rpath/libparpack.2.dylib``, so the listing fails and make
    deletes the binary. Linux needs nothing, because the driver exports
    ``LD_LIBRARY_PATH``.

    The superbuild does not forward ``CMAKE_BUILD_RPATH`` to Palace, so the
    command reconfigures Palace's build tree directly. That relinks
    ``libpalace``, and :func:`run` then builds the superbuild again so that the
    relinked Palace is installed in the same run. Otherwise the next run would
    install different bytes and change the upstream test gate's fingerprint.

    Args:
        build_dir: The superbuild's build directory.
        install_prefix: The install prefix Palace is installed into.
        system: ``platform.system()`` value; defaults to the running platform.

    Returns:
        The command, or ``None`` off Darwin or when the build tree already has
        the rpath.
    """
    if (system or platform.system()) != "Darwin":
        return None
    palace_build = build_dir / PALACE_BUILD_DIR
    rpath = install_prefix / "lib"
    cache = palace_build / "CMakeCache.txt"
    if cache.is_file() and any(
        line.startswith("CMAKE_BUILD_RPATH:") and line.split("=", 1)[1] == str(rpath)
        for line in cache.read_text().splitlines()
    ):
        return None
    return ["cmake", f"-DCMAKE_BUILD_RPATH={rpath}", str(palace_build)]


def unit_test_commands(
    *,
    build_dir: Path,
    install_prefix: Path,
    jobs: int,
) -> list[list[str]]:
    """Build the commands that compile Palace's tests and install them.

    These are what the upstream test gate runs. Upstream's ``palace-tests``
    step does the same two things, but its inner ``make`` gets no jobserver and
    builds serially, so its two commands are run here directly, with ``-j``.
    The install puts ``palace-unit-tests``, Catch2 and the test data into the
    prefix. The data has to be there, because the tests have its path compiled
    in. Nothing of it reaches the wheel: :func:`wheelbuild.assemble.find_palace_binary`
    matches the solver by name.

    Args:
        build_dir: The superbuild's build directory.
        install_prefix: The install prefix Palace is installed into.
        jobs: Parallel build jobs.

    Returns:
        The commands, in the order they run.
    """
    palace_build = build_dir / PALACE_BUILD_DIR
    return [
        ["cmake", "--build", str(palace_build), "--target", "unit-tests", f"-j{jobs}"],
        [
            "cmake",
            "--install",
            str(palace_build / "test" / "unit"),
            "--prefix",
            str(install_prefix),
        ],
    ]


def configure_with_retries(command: Sequence[str], *, cwd: Path) -> None:
    """Run the superbuild's configure, again if it fails.

    Palace's configure downloads its MFEM and hypre patches from
    github.com one commit diff at a time, and a single refused request ends it,
    after an hour of building if this is the x86-64-v3 pass. CMake keeps a
    downloaded file whose hash still matches, so another attempt asks only for
    what is missing. A configure that fails for any other reason fails the same
    way each time, a few minutes later than it would have.

    Args:
        command: The configure command.
        cwd: The superbuild's build directory.

    Raises:
        subprocess.CalledProcessError: If the last attempt fails too.
    """
    for delay in CONFIGURE_RETRY_DELAYS:
        try:
            check_call(command, cwd=cwd)
        except subprocess.CalledProcessError as error:  # noqa: PERF203
            print(
                f"configure exited {error.returncode}; trying again in {delay} s",
                flush=True,
            )
            time.sleep(delay)
        else:
            return
    check_call(command, cwd=cwd)


def drop_inherited_flags(environ: MutableMapping[str, str]) -> list[str]:
    """Remove :data:`INHERITED_FLAG_VARIABLES` from ``environ``.

    Args:
        environ: The environment the superbuild's commands inherit.

    Returns:
        The names that were set, so the caller can say what it dropped.
    """
    return [
        name for name in INHERITED_FLAG_VARIABLES if environ.pop(name, None) is not None
    ]


def run_windows(
    *,
    source_dir: Path,
    build_dir: Path,
    install_prefix: Path,
    jobs: int,
) -> None:
    """Patch, configure and build Palace on Windows, and its tests.

    The order is the carried-patch recipe of :mod:`wheelbuild.patches`: Palace's
    patches committed and stale dependency trees discarded before the configure;
    a pre-pass that only fetches; the dependency patches; then the build; then
    proof that every patch survived it. The tests are built last, as on the
    other platforms (:func:`unit_test_commands`). Their sources compile only
    with Palace's carried patches, which is why they wait for that proof.

    Args:
        source_dir: Palace's checkout, tagged ``upstream-v<version>`` on its
            tarball commit.
        build_dir: Scratch directory for the superbuild.
        install_prefix: Install destination for the Palace tree.
        jobs: Parallel build jobs.
    """
    build_dir.mkdir(parents=True, exist_ok=True)
    patches.prepare_palace(source_dir)
    patches.discard_stale_dependencies(build_dir)
    include = build_dir / WINDOWS_PROJECT_INCLUDE
    # Rewritten only when it differs: the configure depends on it, so touching
    # it on every run would regenerate the superbuild for nothing.
    if not include.is_file() or include.read_text() != patches.PROJECT_INCLUDE:
        include.write_text(patches.PROJECT_INCLUDE)
    configure = windows_cmake_arguments(
        source_dir=source_dir,
        install_prefix=install_prefix,
        project_include=include,
    )
    configure_with_retries(configure, cwd=build_dir)
    check_call(
        ["cmake", "--build", ".", f"-j{jobs}", "--target", *patches.patch_targets()],
        cwd=build_dir,
    )
    patches.apply_dependencies(build_dir)
    # Palace drives LIBXSMM's make with no linker flags off Darwin, so the
    # superbuild's never reach libxsmm.dll. Its Makefile.inc appends ELDFLAGS,
    # which nothing else reads, to its LDFLAGS, and make takes it from the
    # environment.
    check_call(
        ["cmake", "--build", ".", f"-j{jobs}"],
        cwd=build_dir,
        env={"ELDFLAGS": WINDOWS_LINK_FLAGS},
    )
    patches.verify(source_dir, build_dir)
    for command in unit_test_commands(
        build_dir=build_dir, install_prefix=install_prefix, jobs=jobs
    ):
        check_call(command, cwd=build_dir)


def run(
    *,
    source_dir: Path,
    build_dir: Path,
    install_prefix: Path,
    prefix: Path,
    jobs: int,
    compile_flags: str | None = None,
    tests: bool = True,
    system: str | None = None,
) -> None:
    """Configure and build Palace, installing into ``install_prefix``.

    Palace's tests are built and installed too, for the upstream test gate
    (:func:`unit_test_commands`), unless ``tests`` is false. Compiler flags in
    the environment are dropped first; see :data:`INHERITED_FLAG_VARIABLES`. So
    is a build left by a run that had an excluded library on; see
    :func:`wheelbuild.excluded.discard_stale_build`.

    Args:
        source_dir: Palace source tree.
        build_dir: Scratch directory for the superbuild (reuse it to benefit
            from the cached dependency tree).
        install_prefix: Install destination for the Palace tree.
        prefix: MPICH install prefix. Unused on Windows, which has no MPICH.
        jobs: Parallel build jobs.
        compile_flags: See :func:`cmake_arguments`. Linux and macOS only.
        tests: Whether to build and install Palace's tests. Linux and macOS
            only: on Windows they are what proves the carried patches.
        system: ``platform.system()`` value; defaults to the running platform.

    Raises:
        ValueError: If ``compile_flags`` or ``tests=False`` is asked of Windows.
    """
    dropped = drop_inherited_flags(os.environ)
    if dropped:
        print(
            f"superbuild: ignoring {', '.join(dropped)} from the environment",
            flush=True,
        )
    windows = (system or platform.system()) == "Windows"
    if windows and (compile_flags is not None or not tests):
        raise ValueError(
            "the Windows superbuild takes no compile flags or test opt-out"
        )
    excluded.discard_stale_build(build_dir, install_prefix)
    if windows:
        run_windows(
            source_dir=source_dir,
            build_dir=build_dir,
            install_prefix=install_prefix,
            jobs=jobs,
        )
        return
    build_dir.mkdir(parents=True, exist_ok=True)
    configure = cmake_arguments(
        source_dir=source_dir,
        install_prefix=install_prefix,
        mpi_home=mpi_home(prefix),
        compile_flags=compile_flags,
    )
    configure_with_retries(configure, cwd=build_dir)
    check_call(["cmake", "--build", ".", f"-j{jobs}"], cwd=build_dir)
    rpath = build_rpath_command(
        build_dir=build_dir, install_prefix=install_prefix, system=system
    )
    if rpath is not None:
        check_call(rpath, cwd=build_dir)
        check_call(["cmake", "--build", ".", f"-j{jobs}"], cwd=build_dir)
    if not tests:
        return
    for command in unit_test_commands(
        build_dir=build_dir, install_prefix=install_prefix, jobs=jobs
    ):
        check_call(command, cwd=build_dir)


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point for the superbuild step."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--install-prefix", type=Path, required=True)
    parser.add_argument(
        "--prefix",
        type=Path,
        default=Path(sys.prefix),
        help="MPICH install prefix (default: sys.prefix); unused on Windows",
    )
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args(argv)
    run(
        source_dir=args.source_dir,
        build_dir=args.build_dir,
        install_prefix=args.install_prefix,
        prefix=args.prefix,
        jobs=args.jobs,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
