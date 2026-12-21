#!/usr/bin/env bash
# Run one sweep of the upstream test gate: Palace's own test suite, as built
# and installed by the superbuild (wheelbuild/superbuild.py).
#
#   scripts/upstream-test-gate.sh units|regression OUT_DIR
#
# Runs where the build ran: inside the manylinux container on Linux, on the
# runner on macOS, and under MSYS2 UCRT64 bash on Windows, as
# scripts/build-windows.sh does.
#
# Environment:
#   BUILD_ROOT   the build root the driver used (default /build; on Windows a
#                Windows path is accepted, and D:\b is the default)
#   MSMPI_DIR    Windows only: where the driver fetched MS-MPI (default
#                <BUILD_ROOT>-msmpi), whose mpiexec the tests were registered
#                with and whose msmpi.dll they load
#   JOBS         ctest parallelism (default: the core count)
#
# Writes OUT_DIR/tests.json (every registered ctest entry) and
# OUT_DIR/<sweep>.xml (ctest's JUnit report). It exits 0 when ctest ran,
# whatever the tests did: the verdict is `python -m wheelbuild.upstream_gate
# judge`, which knows the test exclusions.
#
# Every entry runs, excluded ones included. ctest gives each its own process,
# so an MFEM abort in one ends only that one.
set -euo pipefail

sweep="${1:?usage: upstream-test-gate.sh units|regression OUT_DIR}"
out="${2:?usage: upstream-test-gate.sh units|regression OUT_DIR}"
case "$(uname -s)" in
  MINGW* | MSYS*)
    build_root="$(cygpath -u "${BUILD_ROOT:-D:\\b}")"
    out="$(cygpath -u "$out")"
    ;;
  *) build_root="${BUILD_ROOT:-/build}" ;;
esac
prefix="$build_root/install"
test_dir="$build_root/superbuild/palace-build/test/unit"
# ctest is native on Windows, and the forward-slash form is the one both it
# and the MSYS2 tools read. Elsewhere a path is already native.
native() { printf '%s\n' "$1"; }
# The longest any one unit entry may run; see the sweeps below.
unit_timeout=600
# One case needs longer than that. Its small eigenmode problems are solved with
# the default direct solver, which is MUMPS in this build, and MUMPS's cost per
# solve on more than one rank is high at that size: 430 unknowns took 1289 s on
# two ranks where STRUMPACK took 174 s, with the same iterations and result.
slow_case="Eigenmode driver: warning of a wave port or an absorbing boundary with a frequency-dependent material"
slow_timeout=1800

case "$(uname -s)" in
  Linux)
    jobs="${JOBS:-$(nproc)}"
    # The tests load the prefix's libraries, as the build's own test listing
    # did, and the container's toolset runtimes, which is why this runs in
    # the image and not on the runner.
    export LD_LIBRARY_PATH="$prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    ;;
  Darwin)
    jobs="${JOBS:-$(sysctl -n hw.logicalcpu)}"
    # ctest from the CMake the driver pinned inside 3.31, in its venv.
    export PATH="$build_root/venv/bin:$PATH"
    # The slow case took 1770 s on two ranks here at 0.20.0.post1, against
    # 724 s on Linux x86_64.
    slow_timeout=3600
    ;;
  MINGW* | MSYS*)
    jobs="${JOBS:-$(nproc)}"
    native() { cygpath -m "$1"; }
    msmpi_dir="$(cygpath -u "${MSMPI_DIR:-$(cygpath -w "$build_root")-msmpi}")"
    # ctest from the CMake scripts/build-windows.sh pinned, in the build root.
    # The tests load the DLLs the build's own test listing did: OpenBLAS from
    # the prefix's bin, libCEED and LIBXSMM from its lib, msmpi.dll, and the
    # GCC runtimes from /ucrt64/bin, already on PATH.
    export PATH="$build_root/cmake-3.31.8-windows-x86_64/bin:$prefix/lib:$msmpi_dir:$PATH"
    # MS-MPI's mpiexec, which the [Parallel] and regression entries run under,
    # then starts its ranks on this machine only.
    export MSMPI_LOCAL_ONLY=1
    # Windows runs the eigenmode driver entries 4-7 times slower than Linux.
    # Palace 0.20.0's "warning of a wave port or an absorbing boundary with a
    # frequency-dependent material", about 70 s on Linux and macOS, timed out
    # at 300 s here and then took 259 s on one rank and 303 s on two. The
    # excluded symlink case still runs to the limit on two ranks: rank 0
    # throws before a barrier rank 1 then waits at forever. The Windows step
    # ceiling in wheels.yml allows for both.
    unit_timeout=900
    slow_timeout=3600
    ;;
  *)
    echo "the upstream test gate does not run on $(uname -s)" >&2
    exit 1
    ;;
esac
export PATH="$prefix/bin:$PATH"

# Ceilings from ticket 04 of the palace-tests effort. The step that runs this
# sets the sweep's own; these stop one hung entry from spending all of it, and
# name the entry that hung.
case "$sweep" in
  units) selection=(-LE '^(regression|long)$') timeout="$unit_timeout" ;;
  regression) selection=(-L '^regression$') timeout=3600 ;;
  *)
    echo "unknown sweep $sweep" >&2
    exit 2
    ;;
esac

# A TIMEOUT property overrides ctest's --timeout for its test alone. The build
# registers the tests without one, so it is added to the registration, once.
registration="$test_dir/CTestTestfile.cmake"
marker="# Written by scripts/upstream-test-gate.sh"
if ! grep -qF "$marker" "$registration"; then
  {
    echo "$marker"
    for ranks in serial mpi; do
      echo "set_tests_properties([==[$ranks-$slow_case]==] PROPERTIES TIMEOUT $slow_timeout)"
    done
  } >>"$registration"
fi

mkdir -p "$out"
ctest --test-dir "$(native "$test_dir")" --show-only=json-v1 >"$out/tests.json"
report="$out/$sweep.xml"
rm -f "$report"
ctest --test-dir "$(native "$test_dir")" "${selection[@]}" -j "$jobs" --timeout "$timeout" \
  --output-on-failure --output-junit "$(native "$report")" || true
if [[ ! -s "$report" ]]; then
  echo "ctest wrote no report to $report" >&2
  exit 1
fi
