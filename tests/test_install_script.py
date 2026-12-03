"""Off-host proofs for install.sh and the image-tag guard (ArchiveLabs/lenny#302).

The installer runs for real, under dash when available (`curl … | sudo sh` runs
dash on Debian/Ubuntu), against a local stand-in for the GitHub repository.
sudo, docker, make, apt and uname are stubs on PATH: the stub make records what
it was asked to run, so no Docker daemon or network is needed.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"
SH = shutil.which("dash") or "sh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}

STUBS = {
    "uname": 'echo Linux',
    "apt": 'exit 0',
    "docker": 'exit 0',
    # Like real sudo: a nested call resets SUDO_USER/SUDO_UID to the caller (root).
    "sudo": '[ "$1" = -E ] && shift\nexport SUDO_USER=root SUDO_UID=0\nexec "$@"',
    "make": 'echo "$SUDO_USER $SUDO_UID | $*" >> "$MAKE_LOG"',
}

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def env(tmp_path):
    """A fake upstream repo, a stub bin dir and a working dir to install into."""
    bin_dir = tmp_path / "bin"
    for name, body in STUBS.items():
        write(bin_dir / name, f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(stat.S_IRWXU)

    upstream = tmp_path / "upstream"
    write(upstream / ".gitignore", "*.env\n.lenny-version\n")
    write(upstream / "compose.yaml", "services: {}\n")
    git("init", "-q", "-b", "main", cwd=upstream)
    git("add", ".", cwd=upstream)
    git("commit", "-qm", "init", cwd=upstream)

    work = tmp_path / "work"
    work.mkdir()
    return {"tmp": tmp_path, "bin": bin_dir, "upstream": upstream, "work": work,
            "log": tmp_path / "make.log"}


def run_install(env, **extra):
    e = {**os.environ, "PATH": f"{env['bin']}{os.pathsep}{os.environ['PATH']}",
         "LENNY_REPO": str(env["upstream"]), "MAKE_LOG": str(env["log"]),
         "SUDO_USER": "alice", "SUDO_UID": "1234", **extra}
    out = subprocess.run([SH, str(INSTALL), "-y"], cwd=env["work"], env=e,
                         stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout


def make_calls(env):
    return env["log"].read_text().splitlines()


def unpack_tarball(env):
    """What older installers left behind: main's files, no .git."""
    lenny = env["work"] / "lenny"
    shutil.copytree(env["upstream"], lenny, ignore=shutil.ignore_patterns(".git"))
    write(lenny / ".env", "LENNY_SEED=keepme\n")
    return lenny


def test_fresh_install_clones_and_starts(env):
    run_install(env)
    lenny = env["work"] / "lenny"
    assert git("status", "--porcelain", cwd=lenny) == ""
    assert git("rev-parse", "--abbrev-ref", "main@{upstream}", cwd=lenny) == "origin/main"
    # The nested sudo must not lose the real user (brew, git ownership need it).
    assert make_calls(env) == ["alice 1234 | -j1 tunnel"]


def test_tarball_is_converted_keeping_env_and_edits(env):
    lenny = unpack_tarball(env)
    with open(lenny / "compose.yaml", "a") as fh:
        fh.write("# local edit\n")
    write(lenny / "docker-compose.yml", "stale\n")     # a file main no longer has
    write(lenny / ".gitignore", "!.env\n")             # must not let the stash take .env

    out = run_install(env)

    assert "Converting ./lenny" in out
    assert (lenny / ".env").read_text() == "LENNY_SEED=keepme\n"
    assert git("status", "--porcelain", cwd=lenny) == "", "make update needs a clean tree"
    stash = git("stash", "show", "-p", "--include-untracked", cwd=lenny)
    assert "# local edit" in stash and "stale" in stash
    assert "LENNY_SEED" not in stash
    assert not (lenny / ".git" / "lenny-converting").exists()
    assert make_calls(env) == ["alice 1234 | -j1 update tunnel"]


def test_interrupted_conversion_resumes(env):
    lenny = unpack_tarball(env)
    with open(lenny / "compose.yaml", "a") as fh:
        fh.write("# local edit\n")
    # Stop part-way: HEAD exists, but tracking and the stash never happened.
    git("init", "-q", cwd=lenny)
    (lenny / ".git" / "lenny-converting").touch()
    git("remote", "add", "origin", str(env["upstream"]), cwd=lenny)
    git("fetch", "-q", "origin", "main", cwd=lenny)
    git("reset", "-q", "origin/main", cwd=lenny)

    assert "Converting ./lenny" in run_install(env)
    assert git("status", "--porcelain", cwd=lenny) == ""
    assert not (lenny / ".git" / "lenny-converting").exists()
    assert (lenny / ".env").exists()


def test_rerun_pulls_and_updates_existing_install(env):
    run_install(env)
    lenny = env["work"] / "lenny"
    write(lenny / ".env", "LENNY_SEED=x\n")
    write(env["upstream"] / "VERSION", "9.9.9\n")
    git("add", ".", cwd=env["upstream"])
    git("commit", "-qm", "release", cwd=env["upstream"])

    out = run_install(env)

    assert "Converting" not in out
    assert (lenny / "VERSION").read_text() == "9.9.9\n"
    assert make_calls(env)[-1] == "alice 1234 | -j1 update tunnel"


def test_pull_images_refuses_outside_a_git_checkout(tmp_path):
    """A tarball tree must fail with a clear message, not 'no prebaked image'."""
    shutil.copytree(ROOT / "docker" / "utils", tmp_path / "docker" / "utils")
    out = subprocess.run(
        ["bash", "-c", "source docker/utils/images.sh && LENNY_ROOT=. lenny_pull_images"],
        cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
    )
    assert out.returncode != 0
    assert "must run from a git checkout" in out.stderr
    assert "no prebaked image" not in out.stderr
