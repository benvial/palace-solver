"""Three libraries may not be redistributed freely, so no wheel may contain them."""

import stat
import zipfile
from pathlib import Path

import pytest

from wheelbuild import excluded, superbuild

#: What Palace, hypre, PETSc and MUMPS say about the excluded libraries
#: whether or not they are linked.
MENTIONS = (
    b'"const": "ParMETIS", Requires *Palace* built with ParMETIS '
    b"(`PALACE_WITH_PARMETIS=ON`)\0PetscPartitionerView_ParMETIS_ASCII\0"
    b"Internal error in PARMETIS wrappers, METIS_IDX_SIZE=\0METIS_NodeND\0"
    b"Linear solver SuperLU requested but Palace was not built with SuperLU "
    b"support!\0Use the SuperLU_DIST sparse direct solver.\0superlu_dist\0"
    b"SuperLU_Dist support not enabled!\0STRUMPACK-MP\0MatSTRUMPACKSetGPU\0"
    b"WBM using MC64 does not support complex numbers\0dmumps_mtransw_\0"
)


def _wheel(directory, members):
    path = directory / "palace_solver-1-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


def _touch(root, *names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def test_a_wheel_that_only_mentions_them_passes(tmp_path):
    wheel = _wheel(
        tmp_path,
        {
            "palace_solver.libs/libpalace.so": MENTIONS,
            "palace_solver.libs/libmetis-0270c5d0.so": b"METIS_NodeND",
            "palace_solver/THIRD-PARTY-NOTICES": b"superbuild/extern/metis",
        },
    )

    excluded.check_wheel(wheel)
    assert excluded.main([str(wheel)]) == 0


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("palace_solver.libs/libparmetis-0270c5d0.so", b""),
        ("palace_solver/.dylibs/libparmetis.dylib", b""),
        ("palace_solver.libs/libmumps_common.so.5.9.1", b"\0ParMETIS_V3_NodeND\0"),
        ("palace_solver/bin/palace-real.exe", b"\0PARMETIS ERROR adjncy is NULL.\0"),
        ("palace_solver/THIRD-PARTY-NOTICES", b"superbuild/extern/parmetis"),
        ("palace_solver.libs/libsuperlu_dist-fa0be488.so.9.3.0", b""),
        ("palace_solver/bin/palace-real.exe", b"\0mc64ad_dist\0"),
        ("palace_solver.libs/libpalace.so", b"\0superlu_dist_GetVersionNumber\0"),
        ("palace_solver/THIRD-PARTY-NOTICES", b"superbuild/extern/superlu_dist"),
        ("palace_solver/.dylibs/libstrumpack.8.1.0.dylib", b""),
        ("palace_solver/bin/palace-real.exe", b"\0MC64ad.cpp\0"),
        ("palace_solver.libs/libmfem.so", b"\0N9strumpack7MPICommE\0"),
        ("palace_solver/THIRD-PARTY-NOTICES", b"superbuild/extern/STRUMPACK"),
    ],
)
def test_a_wheel_with_one_of_them_is_refused(tmp_path, capsys, name, content):
    wheel = _wheel(tmp_path, {"palace_solver/__init__.py": b"", name: content})

    with pytest.raises(excluded.ExcludedLibraryError, match=Path(name).name):
        excluded.check_wheel(wheel)
    assert excluded.main([str(wheel)]) == 1
    assert name in capsys.readouterr().out


@pytest.mark.parametrize(
    ("trace", "library"),
    [
        ("superbuild/extern/parmetis/LICENSE.txt", "ParMETIS"),
        ("superbuild/extern/parmetis-cmake/src/stamp", "ParMETIS"),
        ("install/include/parmetis.h", "ParMETIS"),
        ("install/lib/libparmetis.so", "ParMETIS"),
        ("install/lib/libparmetis.a", "ParMETIS"),
        ("superbuild/extern/superlu_dist/License.txt", "SuperLU_DIST"),
        ("install/lib/libsuperlu_dist.so.9", "SuperLU_DIST"),
        ("install/lib64/libsuperlu_dist.a", "SuperLU_DIST"),
        ("superbuild/extern/STRUMPACK-build/CMakeCache.txt", "STRUMPACK"),
        ("superbuild/extern/zfp/LICENSE", "STRUMPACK"),
        ("install/lib/libstrumpack.a", "STRUMPACK"),
        ("install/lib/libzfp.so.1", "STRUMPACK"),
    ],
)
def test_a_build_with_one_of_them_is_discarded_but_not_mpich_or_openblas(
    tmp_path, trace, library
):
    kept = ("install/lib/libmpi.so.12", "install/lib/libopenblas.so")
    _touch(tmp_path, "superbuild/CMakeCache.txt", *kept, trace)
    directories = tmp_path / "superbuild", tmp_path / "install"

    assert excluded.discard_stale_build(*directories) == (library,)

    assert not (tmp_path / "superbuild").exists()
    assert not (tmp_path / trace).exists()
    assert all((tmp_path / name).is_file() for name in kept)
    assert excluded.discard_stale_build(*directories) == ()


def test_the_removal_copes_with_lib64_being_a_link_to_lib(tmp_path):
    """Which is how :mod:`wheelbuild.prefix` leaves the prefix on Linux."""
    _touch(tmp_path, "install/lib/libsuperlu_dist.so.9.3.0")
    (tmp_path / "install/lib/libsuperlu_dist.so").symlink_to("libsuperlu_dist.so.9.3.0")
    (tmp_path / "install/lib64").symlink_to("lib")

    excluded.discard_stale_build(tmp_path / "superbuild", tmp_path / "install")

    assert list((tmp_path / "install/lib").iterdir()) == []


def test_a_build_without_them_is_kept(tmp_path):
    names = (
        "superbuild/extern/metis/LICENSE.txt",
        "superbuild/extern/mumps/LICENSE",
        "install/lib/libmetis.so",
        "install/lib/libzmumps.so",
    )
    _touch(tmp_path, *names)

    assert (
        excluded.discard_stale_build(tmp_path / "superbuild", tmp_path / "install")
        == ()
    )
    assert all((tmp_path / name).is_file() for name in names)


def test_read_only_files_do_not_stop_the_removal(tmp_path):
    """Git's object files are read-only, and Windows will not delete those."""
    _touch(tmp_path, "superbuild/extern/parmetis/.git/objects/pack/a.pack")
    pack = tmp_path / "superbuild/extern/parmetis/.git/objects/pack/a.pack"
    pack.chmod(stat.S_IREAD)

    assert excluded.discard_stale_build(tmp_path / "superbuild", tmp_path / "install")
    assert not (tmp_path / "superbuild").exists()


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_every_platform_discards_such_a_build_before_it_configures(
    tmp_path, monkeypatch, system
):
    _touch(tmp_path, "superbuild/extern/superlu_dist/License.txt")
    monkeypatch.setattr(superbuild, "mpi_home", lambda prefix: prefix)
    for name in ("prepare_palace", "discard_stale_dependencies", "apply_dependencies"):
        monkeypatch.setattr(superbuild.patches, name, lambda *_args: None)
    monkeypatch.setattr(superbuild.patches, "verify", lambda *_args: None)
    present = []
    monkeypatch.setattr(
        superbuild,
        "check_call",
        lambda *_args, **_kwargs: present.append(
            (tmp_path / "superbuild/extern/superlu_dist").exists()
        ),
    )

    superbuild.run(
        source_dir=tmp_path / "palace",
        build_dir=tmp_path / "superbuild",
        install_prefix=tmp_path / "install",
        prefix=tmp_path / "install",
        jobs=1,
        system=system,
    )

    assert present
    assert not any(present)
