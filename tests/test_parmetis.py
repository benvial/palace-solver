"""ParMETIS may not be redistributed, so no wheel may contain it."""

import stat
import zipfile
from pathlib import Path

import pytest

from wheelbuild import parmetis, superbuild

#: What Palace, PETSc and MUMPS say about ParMETIS whether or not it is linked.
MENTIONS = (
    b'"const": "ParMETIS", Requires *Palace* built with ParMETIS '
    b"(`PALACE_WITH_PARMETIS=ON`)\0PetscPartitionerView_ParMETIS_ASCII\0"
    b"Internal error in PARMETIS wrappers, METIS_IDX_SIZE=\0METIS_NodeND\0"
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


def test_a_wheel_that_only_mentions_parmetis_passes(tmp_path):
    wheel = _wheel(
        tmp_path,
        {
            "palace_solver.libs/libpalace.so": MENTIONS,
            "palace_solver.libs/libmetis-0270c5d0.so": b"METIS_NodeND",
            "palace_solver/THIRD-PARTY-NOTICES": b"superbuild/extern/metis",
        },
    )

    parmetis.check_wheel(wheel)
    assert parmetis.main([str(wheel)]) == 0


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("palace_solver.libs/libparmetis-0270c5d0.so", b""),
        ("palace_solver/.dylibs/libparmetis.dylib", b""),
        ("palace_solver.libs/libsuperlu_dist.so.9", b"\0ParMETIS_V3_NodeND\0"),
        ("palace_solver/bin/palace-real.exe", b"\0PARMETIS ERROR adjncy is NULL.\0"),
        ("palace_solver/THIRD-PARTY-NOTICES", b"superbuild/extern/parmetis"),
    ],
)
def test_a_wheel_with_parmetis_is_refused(tmp_path, capsys, name, content):
    wheel = _wheel(tmp_path, {"palace_solver/__init__.py": b"", name: content})

    with pytest.raises(parmetis.ParmetisFoundError, match=Path(name).name):
        parmetis.check_wheel(wheel)
    assert parmetis.main([str(wheel)]) == 1
    assert name in capsys.readouterr().out


@pytest.mark.parametrize(
    "trace",
    [
        "superbuild/extern/parmetis/LICENSE.txt",
        "superbuild/extern/parmetis-cmake/src/stamp",
        "install/include/parmetis.h",
        "install/lib/libparmetis.so",
        "install/lib/libparmetis.a",
    ],
)
def test_a_build_with_parmetis_is_discarded_but_not_mpich_or_openblas(tmp_path, trace):
    kept = ("install/lib/libmpi.so.12", "install/lib/libopenblas.so")
    _touch(tmp_path, "superbuild/CMakeCache.txt", *kept, trace)

    assert parmetis.discard_stale_build(tmp_path / "superbuild", tmp_path / "install")

    assert not (tmp_path / "superbuild").exists()
    assert not (tmp_path / trace).exists()
    assert all((tmp_path / name).is_file() for name in kept)
    assert not parmetis.discard_stale_build(
        tmp_path / "superbuild", tmp_path / "install"
    )


def test_a_build_without_parmetis_is_kept(tmp_path):
    names = ("superbuild/extern/metis/LICENSE.txt", "install/lib/libmetis.so")
    _touch(tmp_path, *names)

    assert not parmetis.discard_stale_build(
        tmp_path / "superbuild", tmp_path / "install"
    )
    assert all((tmp_path / name).is_file() for name in names)


def test_read_only_files_do_not_stop_the_removal(tmp_path):
    """Git's object files are read-only, and Windows will not delete those."""
    _touch(tmp_path, "superbuild/extern/parmetis/.git/objects/pack/a.pack")
    pack = tmp_path / "superbuild/extern/parmetis/.git/objects/pack/a.pack"
    pack.chmod(stat.S_IREAD)

    assert parmetis.discard_stale_build(tmp_path / "superbuild", tmp_path / "install")
    assert not (tmp_path / "superbuild").exists()


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_every_platform_discards_such_a_build_before_it_configures(
    tmp_path, monkeypatch, system
):
    _touch(tmp_path, "superbuild/extern/parmetis/LICENSE.txt")
    monkeypatch.setattr(superbuild, "mpi_home", lambda prefix: prefix)
    for name in ("prepare_palace", "discard_stale_dependencies", "apply_dependencies"):
        monkeypatch.setattr(superbuild.patches, name, lambda *_args: None)
    monkeypatch.setattr(superbuild.patches, "verify", lambda *_args: None)
    present = []
    monkeypatch.setattr(
        superbuild,
        "check_call",
        lambda *_args, **_kwargs: present.append(
            (tmp_path / "superbuild/extern/parmetis").exists()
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
