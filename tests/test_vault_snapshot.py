# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/vault-snapshot.sh keeps every snapshot in its own store, whatever git's environment says."""
import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a_git_environment_for_another_repository_leaves_the_snapshots_whole(tmp_path):
    """An installation that points git at another object store for its read-only checkout: the snapshot could not read
    its own history ("could not parse HEAD"), and wrote new files' contents to the other store."""
    home, vault, other = tmp_path / "home", tmp_path / "vault", tmp_path / "other"
    for d in (home, vault, other):
        d.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "VAULT_HOST_DIR": str(vault),
           "MYBOT_INSTANCE_ENV": str(tmp_path / "none.env")}
    store = str(home / ".vault-snapshots.git")

    def snapshot(**more):
        subprocess.run(["bash", os.path.join(ROOT, "scripts", "vault-snapshot.sh")], check=True, env={**env, **more},
                       capture_output=True, text=True, timeout=60)

    def git(*args):
        return subprocess.run(["git", f"--git-dir={store}", *args], check=True, env=env, capture_output=True,
                              text=True, timeout=60).stdout

    (vault / "a.md").write_text("one\n")
    snapshot()
    (vault / "b.md").write_text("two\n")
    snapshot(GIT_OBJECT_DIRECTORY=str(other), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(tmp_path / "nowhere"))
    assert git("rev-list", "--count", "HEAD").strip() == "2"
    assert git("show", "HEAD:b.md") == "two\n" and git("fsck", "--connectivity-only") == ""
    assert os.listdir(other) == []
