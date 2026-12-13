"""update.sh: a copied deploy folder brought to a release, keeping what is the operator's."""

import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "update.sh"
pytestmark = pytest.mark.skipif(not shutil.which("sha256sum"), reason="needs coreutils")


def _release(tmp: Path, version: str, compose: str = "services: {}\n") -> Path:
    root = tmp / f"rel-{version}" / f"print-warden-{version}"
    (root / "src" / "print_warden").mkdir(parents=True)
    (root / "src" / "print_warden" / "__init__.py").write_text(f"V = '{version}'\n")
    (root / "slicer").mkdir()
    (root / "slicer" / "house-rules.json").write_text("{}\n")
    (root / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (root / "Dockerfile").write_text("FROM x\n")
    (root / "compose.yml").write_text(compose)
    shutil.copy(SCRIPT, root / "update.sh")
    out = tmp / f"print-warden-{version}.tar.gz"
    with tarfile.open(out, "w:gz") as t:
        t.add(root, arcname=root.name)
    return out


def _run(folder: Path, tag: str, tarball: Path | None):
    env = {"PATH": "/usr/bin:/bin"} | (
        {"PRINT_WARDEN_TARBALL": str(tarball)} if tarball else {}
    )
    return subprocess.run(["sh", str(folder / "update.sh"), tag, "--no-build"], cwd=folder,
                          env=env, capture_output=True, text=True, check=False)  # fmt: skip


def test_a_copied_folder_is_updated_and_keeps_the_operators_files(tmp_path):
    folder = tmp_path / "deploy"
    with tarfile.open(_release(tmp_path, "0.20.0")) as t:
        t.extractall(tmp_path / "x", filter="data")
    shutil.copytree(tmp_path / "x" / "print-warden-0.20.0", folder)
    (folder / "src" / "print_warden" / "gone.py").write_text("")
    (folder / "printers.yaml").write_text("mine\n")
    (folder / ".env").write_text("SECRET=1\n")
    (folder / "data").mkdir()
    (folder / "data" / "jobs.db").write_text("db")
    (folder / "compose.yml").write_text("services: {mine: {}}\n")

    r = _run(folder, "v0.21.0", _release(tmp_path, "0.21.0", "services: {new: {}}\n"))
    assert r.returncode == 0, r.stderr
    assert "0.20.0 -> 0.21.0" in r.stdout and "kept your compose.yml" in r.stdout
    assert "0.21.0" in (folder / "src" / "print_warden" / "__init__.py").read_text()
    assert not (folder / "src" / "print_warden" / "gone.py").exists()
    assert (folder / "printers.yaml").read_text() == "mine\n"
    assert (folder / ".env").read_text() == "SECRET=1\n"
    assert (folder / "data" / "jobs.db").read_text() == "db"
    assert (folder / "compose.yml").read_text() == "services: {mine: {}}\n"
    assert (folder / "compose.yml.new").read_text() == "services: {new: {}}\n"

    # an unedited file follows the release; an edited one stays edited
    (folder / "compose.yml").write_text("services: {new: {}}\n")
    r = _run(folder, "v0.22.0", _release(tmp_path, "0.22.0", "services: {newer: {}}\n"))
    assert r.returncode == 0, r.stderr
    assert (folder / "compose.yml").read_text() == "services: {newer: {}}\n"


def test_it_refuses_a_git_clone_a_bad_tag_and_a_failed_download(tmp_path):
    folder = tmp_path / "deploy"
    folder.mkdir()
    shutil.copy(SCRIPT, folder / "update.sh")
    assert _run(folder, "latest", None).returncode == 2
    (folder / ".git").mkdir()
    r = _run(folder, "v0.21.0", None)
    assert r.returncode == 2 and "git checkout v0.21.0" in r.stderr
    (folder / ".git").rmdir()
    (folder / "compose.yml").write_text("x")
    (folder / "Dockerfile").write_text("x")
    (folder / "printers.yaml").write_text("mine\n")
    r = _run(folder, "v0.21.0", tmp_path / "missing.tar.gz")
    assert r.returncode != 0 and sorted(p.name for p in folder.iterdir()) == [
        "Dockerfile",
        "compose.yml",
        "printers.yaml",
        "update.sh",
    ]
