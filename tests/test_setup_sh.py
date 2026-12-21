# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/setup.sh.in rendered with test values and run under sh with stubbed tools."""
import hashlib
import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE = "ABCDEFGHJKMNPQRSTUVWXYZ234567ABCDEFGHJKMNPQRSTUVWXYZ"
assert len(CODE) == 52
GOOD = hashlib.sha256(b"tarball").hexdigest()
ORIGIN = "https://page.example"

STUBS = {
    # every stub logs "name argv..." (and, for curl, the header file's content) to $STUB_LOG
    "docker": '''
case "$*" in
  "compose version --short") [ -n "${NO_DOCKER:-}" ] && exit 1; echo v2.29.1 ;;
  "version --format {{.Server.Version}}") [ -n "${NO_DOCKER:-}" ] && exit 1; echo 27.0.3 ;;
esac
''',
    "sha256sum": 'cat >/dev/null 2>&1 </dev/null; if [ "$#" -gt 0 ]; then echo "${TARBALL_HASH:-%s}  $1"; else cat | /usr/bin/sha256sum; fi' % GOOD,
    "curl": '''
while [ "$#" -gt 0 ]; do
  case "$1" in
    -H) shift; case "$1" in @*) echo "header-file: $(cat "${1#@}")" >>"$STUB_LOG" ;; esac ;;
    -o) shift; out=$1 ;;
  esac
  last=$1
  shift
done
case "$last" in
  */releases/tags/*) printf '{"assets":[{"name":"other","id":1},{"name":"suslik-1.2.3.tar.gz","id":4242}]}' >"$out" ;;
  *) if [ -n "${TARBALL_SRC:-}" ]; then cp "$TARBALL_SRC" "$out"; else printf tarball >"$out"; fi ;;
esac
''',
    "systemd-run": "",
    "apt-get": "",
    "dpkg": "echo amd64",
    "gpg": '''
case "$*" in
  *--show-keys*) printf '%s' "$GPG_OUT" ;;
  *--dearmor*) while [ "$#" -gt 0 ]; do [ "$1" = -o ] && : >"$2"; shift; done ;;
esac
''',
    "id": 'echo 0',
    "chown": "",
    "ip": 'echo "1.1.1.1 via 203.0.113.1 dev eth0 src 203.0.113.7 uid 0"',
    # `systemctl is-active --quiet UNIT`: active only for the units in $ACTIVE_UNITS
    "systemctl": 'case "$1" in is-active) for u in ${ACTIVE_UNITS:-}; do [ "$u" = "$3" ] && exit 0; done; exit 3 ;; esac',
    "pgrep": 'case "$*" in *"${PGREP_MATCH:-no match}"*) exit 0 ;; esac; exit 1',
    "journalctl": "",
    # `df -Pk /`: the free space the swap file needs, never the test machine's own disk ($DF_FREE_KB, default 50 GB)
    "df": 'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"; '
          'echo "/dev/sda1 100000000 1 ${DF_FREE_KB:-52428800} 1% /"',
    # sshd -t checks the settings (SSHD_T_FAIL: refuses them); sshd -T prints them as sshd reads them
    "sshd": '''
[ -d "$SUSLIK_SSHD_RUNTIME_DIR" ] || { echo "Missing privilege separation directory" >&2; exit 255; }
case "$1" in
  -t) [ -n "${SSHD_T_FAIL:-}" ] && exit 1; exit 0 ;;
  -T) printf '%s\\n' "${SSHD_EFFECTIVE:-port 22}" ;;
esac
''',
    "ufw": '[ -n "${UFW_FAIL:-}" ] && [ "$1" = "${UFW_FAIL}" ] && exit 1; exit 0',
}


@pytest.fixture
def env(tmp_path):
    tpl = open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read()
    script = (tpl.replace("@VERSION@", "1.2.3").replace("@TARBALL_SHA256@", GOOD)
              .replace("@REPO@", "owner/repo").replace("@SETUP_PAGE_ORIGIN@", ORIGIN))
    path = tmp_path / "setup.sh"
    path.write_text(script)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "stub.log"
    for name, body in STUBS.items():
        f = bindir / name
        f.write_text('#!/bin/sh\necho "%s $*" >>"$STUB_LOG"\n%s\n' % (name, body))
        f.chmod(0o755)
    osr = tmp_path / "os-release"
    osr.write_text("ID=ubuntu\nVERSION_ID=\"24.04\"\nVERSION_CODENAME=noble\n")
    e = {"PATH": f"{bindir}:/usr/bin:/bin", "STUB_LOG": str(log), "SUSLIK_DRY_RUN": "1",
         "SUSLIK_SETUP_STATE": str(tmp_path / "state"), "SUSLIK_CHECKOUT": str(tmp_path / "opt"),
         "SUSLIK_ANSWERS_FILE": str(tmp_path / "answers.env"), "SUSLIK_OS_RELEASE": str(osr),
         "HOME": str(tmp_path), "SUSLIK_MEMINFO": str(tmp_path / "meminfo"), "SUSLIK_FSTAB": str(tmp_path / "fstab"),
         "SUSLIK_SSHD_RUNTIME_DIR": str(tmp_path / "run" / "sshd"),
         "SUSLIK_DOCKER_ETC": str(tmp_path / "docker-etc")}
    (tmp_path / "meminfo").write_text("MemTotal:        3905000 kB\nSwapTotal:       1048572 kB\n")
    return type("E", (), {"script": path, "env": e, "state": tmp_path / "state", "log": log, "tmp": tmp_path})


def run(env, *args, stdin=None, extra=None):
    e = dict(env.env, **(extra or {}))
    return subprocess.run(["sh", str(env.script), *args], input=stdin, env=e, capture_output=True, text=True, timeout=60)


def progress(env):
    return [l.split(None, 1)[1] for l in (env.state / "progress").read_text().splitlines()]


def test_bad_code_is_refused_before_anything_happens(env):
    r = run(env, "abc")
    assert r.returncode == 2
    assert "usage: setup.sh [setup code from the setup page]" in r.stderr
    assert not env.state.exists()


def test_not_root_is_refused(env, tmp_path):
    (tmp_path / "bin" / "id").write_text("#!/bin/sh\necho 1000\n")
    r = run(env, CODE)
    assert r.returncode == 2 and "run it with sudo" in r.stderr
    assert not env.state.exists()


def test_code_on_stdin(env):
    r = run(env, "-", stdin=CODE + "\n")
    assert r.returncode == 0, r.stderr
    assert (env.state / "code.sha256").read_text().strip() == hashlib.sha256(CODE.encode()).hexdigest()


def test_progress_lines_for_boot_docker_fetch(env):
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert progress(env) == ["boot running", "boot done", "docker running", "docker done", "fetch running", "fetch done"]
    assert (env.state / "code.sha256").read_text().strip() == hashlib.sha256(CODE.encode()).hexdigest()
    assert oct((env.state / "code.sha256").stat().st_mode & 0o777) == "0o600"
    assert oct(env.state.stat().st_mode & 0o777) == "0o700"
    m = re.search(r"Paste this address into the setup page: https://([a-z2-7]{6})-203-0-113-7\.sslip\.io\n", r.stdout)
    assert m, r.stdout
    assert (env.tmp / "name-prefix").read_text() == m.group(1) + "\n"
    assert "journalctl -u suslik-setup -f" in r.stdout
    assert f"--state {env.state} --code-file" in r.stdout and "setup_boot.py" in r.stdout
    assert not [p for p in env.state.iterdir() if p.name.startswith("code.") and p.name != "code.sha256"]


def test_fetch_token_from_the_answers_file(env):
    (env.tmp / "answers.env").write_text('OWNER_NAME=x\nSUSLIK_FETCH_TOKEN="tok-123"\n')
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    log = env.log.read_text()
    assert "header-file: Authorization: Bearer tok-123" in log
    assert "tok-123" not in "\n".join(l for l in log.splitlines() if not l.startswith("header-file:"))
    assert "tok-123" not in r.stdout + r.stderr
    assert "api.github.com/repos/owner/repo/releases/assets/" in log


def test_fetch_token_from_the_environment_wins(env):
    (env.tmp / "answers.env").write_text("SUSLIK_FETCH_TOKEN=from-file\n")
    r = run(env, CODE, extra={"SUSLIK_FETCH_TOKEN": "from-env"})
    assert r.returncode == 0
    log = env.log.read_text()
    assert "Bearer from-env" in log and "from-file" not in log


def test_public_download_has_no_token_and_uses_the_release_url(env):
    r = run(env, CODE)
    log = env.log.read_text()
    assert "https://github.com/owner/repo/releases/download/v1.2.3/suslik-1.2.3.tar.gz" in log
    assert "header-file" not in log
    assert "would run: tar -xzf" in r.stdout


def test_checkout_already_at_the_version_is_kept(env):
    (env.tmp / "opt").mkdir()
    (env.tmp / "opt" / "VERSION").write_text("1.2.3\n")
    r = run(env, CODE)
    assert r.returncode == 0
    assert "curl" not in env.log.read_text()
    assert progress(env)[-1] == "fetch done"


def test_checksum_mismatch_fails_fetch(env):
    r = run(env, CODE, extra={"TARBALL_HASH": "0" * 64})
    assert r.returncode == 1
    assert progress(env)[-1] == "fetch failed"
    assert "checksum" in (env.state / "fail.message").read_text()
    assert (env.state / "fail.log").exists()
    assert "would run: tar" not in r.stdout
    assert "Paste this address" not in r.stdout


def test_the_code_never_reaches_argv_or_output(env):
    r = run(env, CODE)
    assert r.returncode == 0
    assert CODE not in env.log.read_text()
    assert CODE not in r.stdout + r.stderr
    r2 = run(env, "-", stdin=CODE + "\n")
    assert CODE not in env.log.read_text() + r2.stdout + r2.stderr
    for p in env.state.iterdir():
        assert CODE not in p.read_text(errors="replace")


def test_unsupported_system_fails_docker_with_advice(env, tmp_path):
    (tmp_path / "os-release").write_text("ID=fedora\nVERSION_ID=40\n")
    r = run(env, CODE, extra={"NO_DOCKER": "1"})
    assert r.returncode == 1
    assert progress(env)[-1] == "docker failed"
    msg = (env.state / "fail.message").read_text()
    assert "Ubuntu 22.04/24.04 and Debian 12" in msg
    assert "fetch" not in " ".join(progress(env))


def test_missing_docker_on_a_supported_system_installs_it_with_the_key_check(env):
    r = run(env, CODE, extra={"NO_DOCKER": "1"})
    assert r.returncode == 0, r.stderr
    assert "9DC858229FC7DD38854AE2D88D81803C0EBFCD88" in r.stdout
    # apt waits for a first boot's own package runs instead of failing at once
    assert "apt-get -o DPkg::Lock::Timeout=300 install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin" in r.stdout
    assert "would run: apt-get update" not in r.stdout


def test_the_page_origin_reaches_the_boot_driver_and_only_the_environment_is_used():
    src = open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read()
    assert "--setenv=SETUP_PAGE_ORIGIN=" in src and "SETUP_PAGE_ORIGIN=$SETUP_PAGE_ORIGIN SUSLIK_CLOUD_SERVER=$CLOUD_SERVER nohup" in src
    assert '--setenv=SUSLIK_CLOUD_SERVER="$CLOUD_SERVER"' in src
    import importlib.util
    spec = importlib.util.spec_from_file_location("sb", os.path.join(ROOT, "scripts", "setup_boot.py"))
    sb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sb)
    os.environ["SETUP_PAGE_ORIGIN"] = ORIGIN
    try:
        assert sb.default_origin() == ORIGIN
    finally:
        del os.environ["SETUP_PAGE_ORIGIN"]
    assert sb.default_origin() == sb.DEFAULT_PAGE_ORIGIN


def test_shellcheck_clean(env):
    dev = open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8").read()
    image = re.search(r'^SHELLCHECK_IMAGE="([^"]+)"', dev, re.M).group(1)
    run(env, "abc")  # the fixture has rendered the file
    if shutil.which("shellcheck"):
        cmd = ["shellcheck", "-S", "warning", "-s", "sh", str(env.script)]
    elif shutil.which("docker"):
        # the script goes in on stdin: the daemon may not share this machine's temp directory
        cmd = ["docker", "run", "--rm", "-i", image, "shellcheck", "-S", "warning", "-s", "sh", "-"]
    else:
        pytest.skip("neither shellcheck nor docker is available")
    r = subprocess.run(cmd, input=env.script.read_text(), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr


FPR = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"


def gpg_out(*primaries):
    out = ""
    for f in primaries:
        out += f"pub:-:4096:1:AAAA:1:::-:::scESC::::::23::0:\nfpr:::::::::{f}:\nsub:-:4096:1:BBBB:1::::::e::::::23:\nfpr:::::::::{'B' * 40}:\n"
    return out


def docker_run(env, gpg, tarball=None):
    (env.tmp / "apt").mkdir(exist_ok=True)
    extra = {"NO_DOCKER": "1", "GPG_OUT": gpg, "SUSLIK_DRY_RUN": "", "SUSLIK_APT_DIR": str(env.tmp / "apt"),
             "TARBALL_SRC": str(tarball) if tarball else ""}
    return run(env, CODE, extra=extra)


def test_docker_key_with_the_pinned_fingerprint_is_installed(env):
    r = docker_run(env, gpg_out(FPR))
    assert "docker done" in progress(env)
    assert (env.tmp / "apt" / "sources.list.d" / "docker.list").read_text().startswith("deb [arch=amd64 signed-by=")
    assert (env.tmp / "apt" / "keyrings" / "docker.gpg").exists()
    assert "docker-ce docker-ce-cli containerd.io docker-compose-plugin" in env.log.read_text()


def test_a_docker_installed_here_uses_the_classic_image_store(env):
    import json
    docker_run(env, gpg_out(FPR))
    assert "docker done" in progress(env)
    daemon = env.tmp / "docker-etc" / "daemon.json"
    assert json.loads(daemon.read_text()) == {"features": {"containerd-snapshotter": False}}
    assert oct(daemon.stat().st_mode & 0o777) == "0o644"


def test_an_existing_docker_configuration_is_never_replaced(env):
    (env.tmp / "docker-etc").mkdir()
    (env.tmp / "docker-etc" / "daemon.json").write_text('{"log-driver": "local"}\n')
    docker_run(env, gpg_out(FPR))
    assert "docker done" in progress(env)
    assert (env.tmp / "docker-etc" / "daemon.json").read_text() == '{"log-driver": "local"}\n'
    assert "docker-ce" in env.log.read_text()


def test_a_docker_that_is_already_there_is_left_alone(env):
    r = run(env, CODE, extra={"SUSLIK_DRY_RUN": "", "SUSLIK_APT_DIR": str(env.tmp / "apt")})
    assert "docker done" in progress(env), r.stderr
    assert not (env.tmp / "docker-etc").exists()


def test_docker_key_with_another_fingerprint_fails_the_step(env):
    r = docker_run(env, gpg_out("0" * 40))
    assert r.returncode == 1
    assert progress(env)[-1] == "docker failed"
    assert "fingerprint" in (env.state / "fail.message").read_text()
    assert not (env.tmp / "apt" / "keyrings" / "docker.gpg").exists()
    assert "docker-ce" not in env.log.read_text()


def test_docker_key_file_with_a_second_key_fails_the_step(env):
    r = docker_run(env, gpg_out(FPR, "1" * 40))
    assert r.returncode == 1 and progress(env)[-1] == "docker failed"
    r = docker_run(env, gpg_out("1" * 40, FPR))
    assert r.returncode == 1


def test_fetch_looks_up_the_asset_id_with_the_token_in_a_header_file(env):
    r = run(env, CODE, extra={"SUSLIK_FETCH_TOKEN": "tok-9", "SUSLIK_DRY_RUN": ""})
    log = env.log.read_text()
    assert "releases/tags/v1.2.3" in log
    assert "api.github.com/repos/owner/repo/releases/assets/4242" in log
    assert log.count("header-file: Authorization: Bearer tok-9") == 2
    assert "tok-9" not in "\n".join(l for l in log.splitlines() if not l.startswith("header-file:"))
    assert "tok-9" not in r.stdout + r.stderr


def build_release(tmp_path):
    """A tarball and setup.sh from scripts/release-assets.sh (its test mode, a small tree)."""
    tree = tmp_path / "export"
    (tree / "scripts").mkdir(parents=True)
    (tree / "scripts" / "setup_boot.py").write_text("print('boot')\n")
    (tree / "scripts" / "setup.sh.in").write_text(open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read())
    out = tmp_path / "release"
    e = {**os.environ, "RELEASE_ASSETS_TEST": "1", "RELEASE_ASSETS_EXPORT_DIR": str(tree), "SOURCE_DATE_EPOCH": "1700000000",
         "SETUP_PAGE_ORIGIN": ORIGIN, "REPO": "owner/repo"}
    r = subprocess.run([os.path.join(ROOT, "scripts", "release-assets.sh"), "1.2.3", str(out)], env=e,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return out


def test_the_real_release_tarball_unpacks_into_the_checkout(env):
    out = build_release(env.tmp)
    shutil.copy(out / "setup.sh", env.script)
    os.remove(env.tmp / "bin" / "sha256sum")  # the real one: the baked checksum is the real tarball's
    r = run(env, CODE, extra={"SUSLIK_DRY_RUN": "", "TARBALL_SRC": str(out / "suslik-1.2.3.tar.gz")})
    opt = env.tmp / "opt"
    assert (opt / "scripts" / "setup_boot.py").is_file(), r.stdout + r.stderr
    assert (opt / "VERSION").read_text().strip() == "1.2.3"
    assert not (opt / "suslik-1.2.3").exists()
    assert "fetch done" in progress(env)
    # a second run keeps it
    env.log.write_text("")
    r2 = run(env, CODE, extra={"SUSLIK_DRY_RUN": ""})
    assert "curl" not in env.log.read_text() and "already at 1.2.3" in r2.stdout


def test_handover_fails_when_the_boot_script_is_missing(env):
    (env.tmp / "opt").mkdir()
    (env.tmp / "opt" / "VERSION").write_text("1.2.3\n")
    r = run(env, CODE, extra={"SUSLIK_DRY_RUN": ""})
    assert r.returncode == 1
    assert "Paste this address" not in r.stdout
    assert "setup_boot.py is missing" in r.stderr


# A machine without swap under 8 GB gets a 2 GB swap file (run 45565839536: a 4 GB cloud server
# without swap stopped answering during its first answer); with swap, or 8 GB, nothing.
def _meminfo(env, mem_kb, swap_kb):
    (env.tmp / "meminfo").write_text(f"MemTotal:        {mem_kb} kB\nSwapTotal:       {swap_kb} kB\n")


def test_a_machine_without_swap_gets_a_swap_file(env):
    _meminfo(env, 3905000, 0)
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    for cmd in ("fallocate -l 2G /suslik.swap", "chmod 600 /suslik.swap", "mkswap /suslik.swap", "swapon /suslik.swap"):
        assert f"would run: {cmd}" in lines, cmd
    assert f"would add to {env.tmp / 'fstab'}: /suslik.swap none swap sw 0 0" in lines
    assert progress(env)[:2] == ["boot running", "boot done"]


def test_no_swap_file_without_12_gb_free(env):
    _meminfo(env, 3905000, 0)
    r = run(env, CODE, extra={"DF_FREE_KB": str(11 * 1024 * 1024)})
    assert r.returncode == 0, r.stderr
    assert "No swap file: under 12 GB free on /" in r.stdout and "would run: fallocate" not in r.stdout


@pytest.mark.parametrize("mem_kb,swap_kb", [(3905000, 1048572), (8000000, 0)])
def test_swap_or_8_gb_means_no_swap_file(env, mem_kb, swap_kb):
    _meminfo(env, mem_kb, swap_kb)
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert "suslik.swap" not in r.stdout and "swap file" not in r.stdout



# -- the install's name prefix: <prefix>-<dashed ip>.sslip.io (run 45667015926) ----------------------

def printed_prefix(r):
    m = re.search(r"setup page: https://([a-z0-9]+)-203-0-113-7\.sslip\.io\n", r.stdout)
    assert m, r.stdout + r.stderr
    return m.group(1)


def test_the_prefix_is_made_once_and_kept_for_the_next_run(env):
    first = printed_prefix(run(env, CODE))
    assert re.fullmatch(r"[a-z2-7]{6}", first)
    assert oct((env.tmp / "name-prefix").stat().st_mode & 0o777) == "0o644"
    # setup run again on this machine (a new code from the page): the same name, no new certificate
    assert printed_prefix(run(env, CODE)) == first
    (env.tmp / "name-prefix").unlink()
    assert printed_prefix(run(env, CODE)) != first


def test_the_pages_prefix_from_the_answers_wins_and_is_kept(env):
    (env.tmp / "name-prefix").write_text("abcd23\n")
    (env.tmp / "answers.env").write_text('OWNER_NAME=x\nSUSLIK_NAME_PREFIX="k7m2qx"\n')
    assert printed_prefix(run(env, CODE)) == "k7m2qx"
    assert (env.tmp / "name-prefix").read_text() == "k7m2qx\n"
    # the answers file is gone after the install: the kept one is used
    (env.tmp / "answers.env").unlink()
    assert printed_prefix(run(env, CODE)) == "k7m2qx"


@pytest.mark.parametrize("bad", ["abc", "ABCDEF", "k7m2-qx", "a" * 17, "k7m2qx;id"])
def test_a_bad_prefix_is_never_used(env, bad):
    (env.tmp / "answers.env").write_text(f"SUSLIK_NAME_PREFIX={bad}\n")
    (env.tmp / "name-prefix").write_text(bad + "\n")
    got = printed_prefix(run(env, CODE))
    assert got != bad and re.fullmatch(r"[a-z2-7]{6}", got)


def test_no_public_address_still_names_the_prefix(env, tmp_path):
    (tmp_path / "bin" / "ip").write_text("#!/bin/sh\nexit 1\n")
    (env.tmp / "name-prefix").write_text("k7m2qx\n")
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert "setup page as https://k7m2qx-<its IPv4 address with dashes>.sslip.io" in r.stdout


@pytest.mark.parametrize("ip", ["10.0.2.15", "192.168.1.20", "172.20.0.5", "100.64.3.4", "100.127.0.1"])
def test_a_private_address_stops_before_the_handover_and_prints_the_command_with_the_flag(env, tmp_path, ip):
    (tmp_path / "bin" / "ip").write_text(f'#!/bin/sh\necho "1.1.1.1 via 10.0.0.1 dev eth0 src {ip} uid 0"\n')
    (env.tmp / "name-prefix").write_text("k7m2qx\n")
    r = run(env, CODE)
    assert r.returncode == 1
    assert "Paste this address" not in r.stdout and "would run: python3" not in r.stdout
    assert f"address, {ip}, is private" in r.stderr
    assert "/docs/INSTALL.md#behind-a-router-or-a-clouds-nat" in r.stderr
    assert CODE not in r.stderr and CODE not in r.stdout            # the code is never printed
    lines = [line.strip() for line in r.stderr.splitlines() if line.startswith("  ")]
    assert lines == ["sudo sh setup.sh <setup code> --public-ip <public IPv4 address>"]
    assert "tee" not in r.stderr and str(env.tmp / "answers.env") not in r.stderr   # no root file to edit by hand
    # the command as printed, with the address filled in, sets the machine up under its public name
    again = run(env, CODE, "--public-ip", "203.0.113.9")
    assert again.returncode == 0, again.stderr
    assert "Paste this address into the setup page: https://k7m2qx-203-0-113-9.sslip.io\n" in again.stdout
    assert "--public-name k7m2qx-203-0-113-9.sslip.io" in again.stdout
    assert "--report-address https://k7m2qx-203-0-113-9.sslip.io" in again.stdout
    assert not (env.tmp / "answers.env").exists()


def test_the_public_address_seen_from_the_internet_is_filled_in(env, tmp_path):
    (tmp_path / "bin" / "ip").write_text('#!/bin/sh\necho "1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.2.15 uid 0"\n')
    (tmp_path / "bin" / "curl").write_text('#!/bin/sh\ncase "$*" in *api.ipify.org*) printf 198.51.100.4 ;; esac\n')
    r = run(env, CODE)
    assert r.returncode == 1
    assert "  sudo sh setup.sh <setup code> --public-ip 198.51.100.4\n" in r.stderr


def test_a_public_name_flag_is_the_address_printed(env, tmp_path):
    (tmp_path / "bin" / "ip").write_text('#!/bin/sh\necho "1.1.1.1 via 10.0.2.2 dev ens3 src 10.0.2.15 uid 0"\n')
    r = run(env, CODE, "--public-name", "Home.Example.com", "--no-report")
    assert r.returncode == 0, r.stderr
    assert "Paste this address into the setup page: https://home.example.com\n" in r.stdout
    assert "--public-name home.example.com" in r.stdout and "--report-address" not in r.stdout
    assert "tells the setup page" not in r.stdout


@pytest.mark.parametrize("args, says", [
    (["--public-ip", "10.0.0.7"], "not a public IPv4 address"),
    (["--public-ip", "203.0.113.999"], "not a public IPv4 address"),
    (["--public-name", "bad_name"], "not a host name"),
    (["--public-ip", "203.0.113.7", "--public-name", "a.example.com"], "not both"),
    (["--public-ip"], "needs a value"),
    (["--frobnicate"], "unknown flag"),
])
def test_bad_flags_are_refused(env, args, says):
    r = run(env, CODE, *args)
    assert r.returncode == 2 and says in r.stderr
    assert "would run: python3" not in r.stdout


def test_flags_go_before_the_code_too_and_the_address_is_reported_by_default(env):
    r = run(env, "--public-ip=203.0.113.9", CODE)
    assert r.returncode == 0, r.stderr
    m = re.search(r"--report-address https://([a-z2-7]{6})-203-0-113-9\.sslip\.io", r.stdout)
    assert m, r.stdout
    assert "Setup tells the setup page this address by itself" in r.stdout


def test_a_public_address_flag_needs_a_code(env):
    r = run(env, "--public-ip", "203.0.113.9", extra={"SUSLIK_NO_TTY": "1"})
    assert r.returncode == 2 and "go with a setup code" in r.stderr


def test_a_new_run_forgets_the_last_runs_sign_in(env):
    env.state.mkdir(mode=0o700)
    for name in ("signin.early", "signin.early.used", "signin-early", "signin.done", "signin.code"):
        (env.state / name).write_text("x")
    assert run(env, CODE).returncode == 0
    assert not [n for n in ("signin.early", "signin.early.used", "signin-early", "signin.done", "signin.code")
                if (env.state / n).exists()]


def test_setup_sh_forgets_what_status_py_lists_as_a_runs_files():
    status = open(os.path.join(ROOT, "stack", "setup", "status.py"), encoding="utf-8").read()
    names = re.search(r"RUN_FILES = \(([^)]*)\)", status).group(1)
    sh = open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read()
    for name in re.findall(r'"([^"]+)"', names):
        assert f'"$STATE/{name}"' in sh, name


@pytest.mark.parametrize("ip", ["100.63.255.1", "100.128.0.1", "172.15.0.1", "172.32.0.1", "11.0.0.1"])
def test_public_neighbours_of_the_private_ranges_are_used(env, tmp_path, ip):
    (tmp_path / "bin" / "ip").write_text(f'#!/bin/sh\necho "1.1.1.1 via 10.0.0.1 dev eth0 src {ip} uid 0"\n')
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert re.search(r"setup page: https://[a-z2-7]{6}-%s\.sslip\.io\n" % ip.replace(".", "-"), r.stdout)


def test_an_own_name_behind_nat_is_the_address_printed(env, tmp_path):
    (tmp_path / "bin" / "ip").write_text('#!/bin/sh\necho "1.1.1.1 via 10.0.2.2 dev ens3 src 10.0.2.15 uid 0"\n')
    (env.tmp / "answers.env").write_text("SUSLIK_PUBLIC_NAME=myhome-203-0-113-9.sslip.io\n")
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert "Paste this address into the setup page: https://myhome-203-0-113-9.sslip.io\n" in r.stdout
    assert "would run: python3" in r.stdout


@pytest.mark.parametrize("bad", ["My.Name", "a b.sslip.io", ".sslip.io", "x..sslip.io", "x;id"])
def test_a_bad_own_name_is_never_printed(env, bad):
    (env.tmp / "answers.env").write_text(f"SUSLIK_PUBLIC_NAME={bad}\n")
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert f"https://{bad}\n" not in r.stdout and re.search(r"https://[a-z2-7]{6}-203-0-113-7\.sslip\.io", r.stdout)


def test_a_setup_still_running_is_replaced_by_the_next_run():
    # a failed setup_boot.py waits for a retry and keeps the unit: systemd-run alone refused the second run
    tpl = open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read()
    branch = tpl[tpl.index("elif command -v systemd-run"):]
    assert branch.index("systemctl stop suslik-setup") < branch.index("systemctl reset-failed suslik-setup") \
        < branch.index("systemd-run --unit=suslik-setup")


def test_a_run_after_a_failure_starts_with_a_clean_progress(env):
    env.state.mkdir()
    (env.state / "progress").write_text("1 install done\n2 assistant failed\n")
    for name in ("fail.message", "fail.log", "retry", "action.json"):
        (env.state / name).write_text("old\n")
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert progress(env) == ["boot running", "boot done", "docker running", "docker done", "fetch running", "fetch done"]
    assert not any((env.state / n).exists() for n in ("fail.message", "fail.log", "retry", "action.json"))


def test_a_finished_setup_keeps_its_state(env):
    env.state.mkdir()
    (env.state / "result.json").write_text("{}\n")
    (env.state / "progress").write_text("1 suslik done\n")
    run(env, CODE)
    assert progress(env)[0] == "suslik done"


# ---- the Telegram backup's prebuilt Go tools (contract §6): fetched for this machine, checked, never fatal

TOOLS = ("getmedia", "getcontacts", "getchatmembers", "tdl")


def _release_with_tools(env, machine="x86_64", tamper=None, token=False):
    """A real release with the tools (release-assets.sh TELEGRAM_TOOLS); curl serves each asset from it, by its
    public URL or, with a token, by the API asset id; `tamper` names an asset served with other bytes."""
    tools = env.tmp / "tools"
    tools.mkdir()
    for a in ("amd64", "arm64"):
        for t in TOOLS:
            (tools / f"{t}-linux-{a}").write_bytes(f"{t} {a}".encode())
    tree = env.tmp / "export"
    (tree / "scripts").mkdir(parents=True)
    (tree / "scripts" / "setup_boot.py").write_text("print('boot')\n")
    (tree / "scripts" / "setup.sh.in").write_text(open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read())
    out = env.tmp / "release"
    e = {**os.environ, "RELEASE_ASSETS_TEST": "1", "RELEASE_ASSETS_EXPORT_DIR": str(tree), "SOURCE_DATE_EPOCH": "1700000000",
         "SETUP_PAGE_ORIGIN": ORIGIN, "REPO": "owner/repo", "TELEGRAM_TOOLS": str(tools)}
    r = subprocess.run([os.path.join(ROOT, "scripts", "release-assets.sh"), "1.2.3", str(out)], env=e, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    if tamper:
        (out / tamper).write_bytes(b"not what SHA256SUMS says")
    names = sorted(os.listdir(out))
    assets = ",".join('{"name":"%s","id":%d}' % (n, 100 + i) for i, n in enumerate(names))
    bindir = env.tmp / "bin"
    (bindir / "curl").write_text('''#!/bin/sh
echo "curl $*" >>"$STUB_LOG"
while [ "$#" -gt 0 ]; do
  case "$1" in -o) shift; out=$1 ;; -H) shift ;; esac
  last=$1; shift
done
case "$last" in
  */releases/tags/*) printf '{"assets":[%s]}' >"$out" ;;
  */releases/assets/*) id=${last##*/}; i=100; for n in %s; do [ "$i" = "$id" ] && cp "%s/$n" "$out" && exit 0; i=$((i + 1)); done; exit 22 ;;
  */releases/download/*) cp "%s/${last##*/}" "$out" || exit 22 ;;
esac
''' % (assets, " ".join(names), out, out))
    (bindir / "uname").write_text(f"#!/bin/sh\n[ \"$1\" = -m ] && echo {machine} || /bin/uname \"$@\"\n")
    (bindir / "uname").chmod(0o755)
    shutil.copy(out / "setup.sh", env.script)
    os.remove(bindir / "sha256sum")     # the real one
    extra = {"SUSLIK_DRY_RUN": ""}
    if token:
        extra["SUSLIK_FETCH_TOKEN"] = "tok-7"
    return out, extra


@pytest.mark.parametrize("machine,arch,token", [("x86_64", "amd64", False), ("aarch64", "arm64", False), ("x86_64", "amd64", True)])
def test_the_prebuilt_telegram_tools_of_this_machine_are_fetched_and_checked(env, machine, arch, token):
    out, extra = _release_with_tools(env, machine, token=token)
    r = run(env, CODE, extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    pre = env.tmp / "opt" / "telegram-backup" / "prebuilt"
    assert sorted(os.listdir(pre)) == sorted(["SHA256SUMS"] + [f"{t}-linux-{arch}" for t in TOOLS])
    for t in TOOLS:
        name = f"{t}-linux-{arch}"
        assert (pre / name).read_bytes() == (out / name).read_bytes() and os.access(pre / name, os.X_OK)
    assert f"Fetched the prebuilt Telegram tools for linux/{arch}" in r.stdout
    assert progress(env)[-1] == "fetch done"
    log = env.log.read_text()
    if token:
        assert "releases/download" not in log and log.count("releases/tags/v1.2.3") == 1     # one lookup for all assets
        assert "tok-7" not in log + r.stdout + r.stderr
    # a second run finds them checked and fetches nothing
    env.log.write_text("")
    r2 = run(env, CODE, extra=extra)
    assert r2.returncode == 0 and "curl" not in env.log.read_text() and "already at 1.2.3" in r2.stdout


def test_a_tool_that_does_not_match_its_checksum_is_not_used_and_setup_goes_on(env):
    out, extra = _release_with_tools(env, tamper="getcontacts-linux-amd64")
    r = run(env, CODE, extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "getcontacts-linux-amd64 does not match its checksum; not using it" in r.stdout
    pre = env.tmp / "opt" / "telegram-backup" / "prebuilt"
    assert not (pre / "getcontacts-linux-amd64").exists() and not (pre / "getchatmembers-linux-amd64").exists()
    assert progress(env)[-1] == "fetch done" and "Paste this address" in r.stdout


def test_a_tool_the_release_does_not_have_is_not_fatal(env):
    out, extra = _release_with_tools(env)
    os.remove(out / "getmedia-linux-amd64")
    r = run(env, CODE, extra=extra)
    assert r.returncode == 0 and "Could not fetch getmedia-linux-amd64" in r.stdout
    assert not (env.tmp / "state" / "fail.message").exists()
    assert not os.path.exists(env.tmp / "opt" / "telegram-backup" / "prebuilt" / "getmedia-linux-amd64")



# ---- `setup.sh update`: a server made from an older release, updated to this one (scripts/update_release.py)

def _installed(env, version="1.2.0", finished=True, manifest=True):
    opt = env.tmp / "opt"
    opt.mkdir(exist_ok=True)
    (opt / "VERSION").write_text(version + "\n")
    if manifest:
        (opt / "MANIFEST.sha256").write_text(f"{'0' * 64}  VERSION\n")
    env.state.mkdir(exist_ok=True)
    if finished:
        (env.state / "result.json").write_text("{}\n")
    return opt


def _untouched(env, r):
    """Nothing was downloaded, unpacked or handed over, and the setup's own state was not written."""
    log = env.log.read_text() if env.log.exists() else ""
    assert "curl" not in log and "would run: tar" not in r.stdout and "update_release.py" not in r.stdout
    assert not (env.state / "code.sha256").exists() and not (env.state / "progress").exists()


@pytest.mark.parametrize("case,said", [
    ("nothing", "there is no Suslik server in"),
    ("git", "is a git checkout; update it with: cd"),
    ("no-manifest", "was not made from a release (it has no MANIFEST.sha256)"),
    ("unfinished", "setup has not finished on this machine"),
    ("setup-unit", "setup is still running here"),
    ("setup-process", "setup is still running here"),
    ("update-unit", "an update is already running"),
    ("newer", "this server runs v1.10.0, newer than v1.2.3; an update never goes back"),
    ("rc-newer", "this server runs v1.2.4-rc1, newer than v1.2.3"),
])
def test_update_refuses_what_it_cannot_update_and_touches_nothing(env, case, said):
    extra = {}
    if case == "git":
        _installed(env)
        (env.tmp / "opt" / ".git").mkdir()
    elif case == "no-manifest":
        _installed(env, manifest=False)
    elif case == "unfinished":
        _installed(env, finished=False)
    elif case == "setup-unit":
        _installed(env)
        extra["ACTIVE_UNITS"] = "suslik-setup"
    elif case == "setup-process":
        _installed(env)
        extra["PGREP_MATCH"] = "setup_boot"
    elif case == "update-unit":
        _installed(env)
        extra["ACTIVE_UNITS"] = "suslik-update"
    elif case == "newer":
        _installed(env, "1.10.0")           # 1.10 > 1.2: numbers, not letters
    elif case == "rc-newer":
        _installed(env, "1.2.4-rc1")
    r = run(env, "update", extra=extra)
    assert r.returncode == 1, r.stdout + r.stderr
    assert said in r.stderr
    _untouched(env, r)


def test_update_is_root_only(env, tmp_path):
    _installed(env)
    (tmp_path / "bin" / "id").write_text("#!/bin/sh\necho 1000\n")
    r = run(env, "update")
    assert r.returncode == 2 and "run it with sudo" in r.stderr
    _untouched(env, r)


def test_update_to_the_version_it_runs_is_nothing_to_do(env):
    _installed(env, "1.2.3")
    r = run(env, "update")
    assert r.returncode == 0 and "This server is already at v1.2.3." in r.stdout
    _untouched(env, r)


@pytest.mark.parametrize("installed", ["1.2.2", "1.2.3-rc2", "1.2.3-rc.10", "1.1.99", "0.9"])
def test_update_from_an_older_release_including_its_release_candidates(env, installed):
    _installed(env, installed)
    r = run(env, "update")
    assert r.returncode == 0, r.stdout + r.stderr
    staging = f"{env.tmp}/state.private/update/v1.2.3"
    assert re.search(r"would run: tar -xzf \S+/suslik-1\.2\.3\.tar\.gz -C %s --strip-components=1" % re.escape(staging), r.stdout)
    assert (f"would run: python3 {staging}/scripts/update_release.py --staged {staging} "
            f"--checkout {env.tmp}/opt --state {env.state}") in r.stdout
    assert "https://github.com/owner/repo/releases/download/v1.2.3/suslik-1.2.3.tar.gz" in env.log.read_text()
    assert not (env.state / "code.sha256").exists() and not (env.state / "progress").exists()


def test_update_with_a_download_that_does_not_match_unpacks_nothing(env):
    _installed(env)
    r = run(env, "update", extra={"TARBALL_HASH": "0" * 64})
    assert r.returncode == 1 and "does not match its checksum" in r.stderr
    assert "would run: tar" not in r.stdout and "update_release.py" not in r.stdout


def test_update_never_installs_docker(env):
    _installed(env)
    r = run(env, "update", extra={"NO_DOCKER": "1"})
    assert r.returncode == 1 and "Docker is missing or too old" in r.stderr
    assert "apt-get" not in env.log.read_text() and "curl" not in env.log.read_text()


def test_an_update_that_stopped_after_its_files_were_in_is_finished_by_the_same_command(env):
    _installed(env, "1.2.3")
    (env.tmp / "state.private").mkdir()
    (env.tmp / "state.private" / "update.json").write_text('{"phase": 4}')
    r = run(env, "update")
    assert r.returncode == 0, r.stderr
    assert f"would run: python3 {env.tmp}/opt/scripts/update_release.py --finish --checkout {env.tmp}/opt" in r.stdout
    assert "curl" not in env.log.read_text()


@pytest.mark.parametrize("installed,code", [("1.2.0", 1), ("1.2.3", 0)])
def test_setup_again_on_a_finished_server_stops_before_unpacking_and_names_the_update(env, installed, code):
    _installed(env, installed)
    before = (env.tmp / "opt" / "VERSION").read_text()
    r = run(env, CODE, extra={"SUSLIK_DRY_RUN": ""})
    assert r.returncode == code, r.stdout + r.stderr
    _untouched(env, r)
    assert "systemd-run" not in env.log.read_text() and "Paste this address" not in r.stdout
    assert (env.tmp / "opt" / "VERSION").read_text() == before
    if code:
        assert "this machine is already set up (Suslik v1.2.0). To update it to v1.2.3, run:" in r.stderr
        assert ("curl -fsSL https://github.com/owner/repo/releases/download/v1.2.3/setup.sh | sudo sh -s -- update"
                in r.stderr)
    else:
        assert "already set up (Suslik v1.2.3); there is nothing to do" in r.stdout


FAKE_UPDATER = """import json, os, sys
a = sys.argv[1:]
print("updater says hello", flush=True)
open(os.environ["HANDOFF_LOG"], "w").write(json.dumps({"argv": a, "script": os.path.abspath(__file__)}))
state = a[a.index("--state") + 1]
open(state + ".private/update.result", "w").write(os.environ.get("UPDATE_RC", "0") + "\\n")
"""


def _real_update(env, systemd=True, rc="0"):
    """A real release (release-assets.sh) whose scripts/update_release.py only records how it was started; the
    tarball is unpacked for real, and the hand-off runs (systemd-run runs the command here and now)."""
    tree = env.tmp / "export"
    (tree / "scripts").mkdir(parents=True)
    (tree / "scripts" / "update_release.py").write_text(FAKE_UPDATER)
    (tree / "scripts" / "setup.sh.in").write_text(open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read())
    out = env.tmp / "release"
    e = {**os.environ, "RELEASE_ASSETS_TEST": "1", "RELEASE_ASSETS_EXPORT_DIR": str(tree), "SOURCE_DATE_EPOCH": "1700000000",
         "SETUP_PAGE_ORIGIN": ORIGIN, "REPO": "owner/repo"}
    r = subprocess.run([os.path.join(ROOT, "scripts", "release-assets.sh"), "1.2.3", str(out)], env=e, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    shutil.copy(out / "setup.sh", env.script)
    os.remove(env.tmp / "bin" / "sha256sum")
    (env.tmp / "bin" / "systemd-run").write_text('#!/bin/sh\necho "systemd-run $*" >>"$STUB_LOG"\n'
                                                 'while [ "$#" -gt 0 ]; do case "$1" in --*) shift ;; *) break ;; esac; done\n'
                                                 'exec "$@"\n')
    (env.tmp / "systemd").mkdir()
    opt = _installed(env)
    (opt / "secrets.env").write_text("OWNER_KEY=kept\n")
    extra = {"SUSLIK_DRY_RUN": "", "TARBALL_SRC": str(out / "suslik-1.2.3.tar.gz"), "HANDOFF_LOG": str(env.tmp / "handoff.json"),
             "UPDATE_RC": rc, "SUSLIK_SYSTEMD_DIR": str(env.tmp / ("systemd" if systemd else "none"))}
    return run(env, "update", extra=extra)


@pytest.mark.parametrize("systemd", [True, False])
def test_update_unpacks_into_a_private_staging_directory_and_hands_over_to_its_own_updater(env, systemd):
    r = _real_update(env, systemd)
    assert r.returncode == 0, r.stdout + r.stderr
    staging = env.tmp / "state.private" / "update" / "v1.2.3"
    assert (staging / "VERSION").read_text() == "1.2.3\n" and (staging / "MANIFEST.sha256").is_file()
    assert oct((env.tmp / "state.private").stat().st_mode & 0o777) == "0o700"
    got = json.loads((env.tmp / "handoff.json").read_text())
    assert got["script"] == str(staging / "scripts" / "update_release.py")       # the NEW release's code
    assert got["argv"] == ["--staged", str(staging), "--checkout", str(env.tmp / "opt"), "--state", str(env.state)]
    log = env.log.read_text()
    assert ("systemd-run --unit=suslik-update --collect" in log) == systemd
    if not systemd:
        assert "updater says hello" in r.stdout          # its log followed in the foreground
    # the checkout itself is the updater's to change: setup.sh unpacked nothing into it
    assert sorted(p.name for p in (env.tmp / "opt").iterdir()) == ["MANIFEST.sha256", "VERSION", "secrets.env"]
    assert (env.tmp / "opt" / "VERSION").read_text() == "1.2.0\n"
    assert not (env.state / "code.sha256").exists()


def test_an_update_that_fails_fails_setup_sh_too(env):
    r = _real_update(env, rc="1")
    assert r.returncode == 1 and "the update did not finish (its log: journalctl -u suslik-update)" in r.stderr


# -- a new cloud server's own defences (SUSLIK_CLOUD_SERVER=1, the setup page's cloud-init) -----------

KEYS_ONLY = "port 22\npasswordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin without-password"
UFW_ORDER = ["ufw default deny incoming", "ufw default allow outgoing", "ufw allow 22/tcp", "ufw allow 80/tcp",
             "ufw allow 443/tcp", "ufw --force enable"]


def cloud(env, **extra):
    """A real (not dry) run on a new cloud server; the fetch step fails on the stub tarball, which is fine:
    the boot step is what is looked at."""
    dropin = env.tmp / "ssh" / "sshd_config.d" / "00-suslik.conf"
    e = {"SUSLIK_DRY_RUN": "", "SUSLIK_CLOUD_SERVER": "1", "SUSLIK_SSHD_DROPIN": str(dropin), "SSHD_EFFECTIVE": KEYS_ONLY}
    e.update(extra)
    return run(env, CODE, extra=e), dropin


def stub_calls(env, name):
    return [l for l in env.log.read_text().splitlines() if l.split(" ", 1)[0] == name]


def test_a_machine_of_the_owners_own_keeps_its_ssh_and_firewall(env):
    r = run(env, CODE)
    assert r.returncode == 0, r.stderr
    assert not stub_calls(env, "ufw") and not stub_calls(env, "sshd")
    assert "sshd_config.d" not in r.stdout and "ufw" not in r.stdout
    r = run(env, CODE, extra={"SUSLIK_DRY_RUN": "", "SUSLIK_SSHD_DROPIN": str(env.tmp / "dropin.conf")})
    assert not stub_calls(env, "ufw") and not stub_calls(env, "sshd")
    assert not (env.tmp / "dropin.conf").exists()
    # anything but exactly 1 is not a cloud server
    r = run(env, CODE, extra={"SUSLIK_CLOUD_SERVER": "yes"})
    assert r.returncode == 0, r.stderr
    assert "ufw" not in r.stdout and "sshd_config.d" not in r.stdout


def test_a_cloud_server_takes_ssh_keys_only_and_lets_in_only_ssh_and_https(env):
    r, dropin = cloud(env)
    assert progress(env)[:2] == ["boot running", "boot done"], r.stdout + r.stderr
    text = dropin.read_text()
    lines = [l for l in text.splitlines() if not l.startswith("#")]
    assert lines == ["PasswordAuthentication no", "KbdInteractiveAuthentication no", "PermitRootLogin prohibit-password"]
    assert "provider's console" in text
    assert oct(dropin.stat().st_mode & 0o777) == "0o644"
    assert (env.tmp / "run" / "sshd").stat().st_mode & 0o777 == 0o755
    # checked, then checked as sshd reads it, then ssh reloaded
    assert stub_calls(env, "sshd") == ["sshd -t", "sshd -T"]
    assert "systemctl try-reload-or-restart ssh.service" in env.log.read_text()
    # nothing comes in but 22, 80 and 443, and the firewall is switched on last
    assert stub_calls(env, "ufw") == UFW_ORDER
    assert "firewall: only ssh (22) and HTTPS (80, 443) come in" in r.stdout
    assert "ssh: keys only (password logins off)" in r.stdout


def test_cloud_preserves_an_active_ssh_runtime_directory(env):
    runtime = env.tmp / "run" / "sshd"
    runtime.mkdir(parents=True, mode=0o700)
    r, _ = cloud(env)
    assert progress(env)[:2] == ["boot running", "boot done"], r.stdout + r.stderr
    assert runtime.stat().st_mode & 0o777 == 0o700


def test_a_dry_cloud_run_says_what_it_would_do(env):
    r = run(env, CODE, extra={"SUSLIK_CLOUD_SERVER": "1"})
    assert r.returncode == 0, r.stderr
    assert "PasswordAuthentication no, KbdInteractiveAuthentication no, PermitRootLogin prohibit-password" in r.stdout
    assert [l.removeprefix("would run: ") for l in r.stdout.splitlines() if l.startswith("would run: ufw")] == UFW_ORDER
    assert not stub_calls(env, "ufw")


def test_ssh_settings_sshd_refuses_are_taken_back_and_stop_setup(env):
    r, dropin = cloud(env, SSHD_T_FAIL="1")
    assert r.returncode == 1
    assert progress(env) == ["boot running", "boot failed"]
    assert not dropin.exists()
    assert (env.state / "fail.message").read_text().strip() == "could not turn off ssh password logins: sshd refused the settings"
    assert not stub_calls(env, "ufw")


def test_an_earlier_setting_that_keeps_passwords_on_stops_setup(env):
    # an image's own drop-in read before ours (or a Match block) wins: setup does not pretend
    r, _ = cloud(env, SSHD_EFFECTIVE=KEYS_ONLY.replace("passwordauthentication no", "passwordauthentication yes"))
    assert r.returncode == 1
    assert progress(env) == ["boot running", "boot failed"]
    assert 'sshd -T does not show "passwordauthentication no"' in (env.state / "fail.message").read_text()
    r, _ = cloud(env, SSHD_EFFECTIVE=KEYS_ONLY.replace("without-password", "yes"))
    assert r.returncode == 1 and "permitrootlogin without-password" in (env.state / "fail.message").read_text()


def test_a_firewall_that_will_not_switch_on_stops_setup(env):
    r, _ = cloud(env, UFW_FAIL="--force")
    assert r.returncode == 1
    assert progress(env) == ["boot running", "boot failed"]
    assert (env.state / "fail.message").read_text().strip() == "could not switch on the firewall (ufw)"


def test_a_server_without_ufw_installs_it_waiting_for_apt(env):
    os.remove(env.tmp / "bin" / "ufw")
    if shutil.which("ufw", path="/usr/sbin:/sbin:/usr/bin:/bin"):
        pytest.skip("this machine has its own ufw on the path setup.sh uses")
    r = run(env, CODE, extra={"SUSLIK_CLOUD_SERVER": "1"})
    assert "would run: apt-get -o DPkg::Lock::Timeout=300 install -y ufw" in r.stdout


def test_the_boot_driver_learns_it_runs_on_a_cloud_server(env):
    tpl = open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read()
    handover = tpl[tpl.index("handover() {"):]
    assert '--setenv=SUSLIK_CLOUD_SERVER="$CLOUD_SERVER"' in handover
    assert "SUSLIK_CLOUD_SERVER=$CLOUD_SERVER nohup" in handover

# -- no setup code: the questions in the terminal (scripts/setup_terminal.py) ----------------------------------

def test_without_a_code_and_without_a_terminal_it_needs_answers(env):
    r = run(env, extra={"SUSLIK_NO_TTY": "1"})
    assert r.returncode == 2 and "no terminal to ask in" in r.stderr
    assert not (env.state / "progress").exists()


def test_without_a_code_it_fetches_asks_then_installs_docker_and_goes(env):
    """The order: boot and fetch (the questions are in the release), the questions, Docker, then setup."""
    r = run(env, extra={"SUSLIK_NO_TTY": "1"}, stdin="")
    assert r.returncode == 2                                                   # no answers yet: see above
    (env.tmp / "answers.env").write_text("OWNER_NAME=Alex\nAI_PROVIDER=claude-subscription\nOWNER_TZ=UTC\n")
    r = run(env, extra={"SUSLIK_NO_TTY": "1"})
    assert r.returncode == 0, r.stderr
    assert progress(env) == ["boot running", "boot done", "fetch running", "fetch done", "boot running", "boot done",
                             "docker running", "docker done"]
    go = [l for l in r.stdout.splitlines() if "setup_terminal.py" in l]
    assert len(go) == 1 and go[0].endswith(f"go --state {env.state} --answers {env.tmp / 'answers.env'} --no-input") \
        or "setup_terminal.py go" in go[0], r.stdout
    assert "Paste this address" not in r.stdout                               # no page to paste into
    assert not (env.state / "code.sha256").exists()                           # setup_terminal.py makes the code


def test_without_a_code_the_step_logs_are_not_dumped(env):
    (env.tmp / "answers.env").write_text("OWNER_NAME=Alex\nAI_PROVIDER=claude-subscription\nOWNER_TZ=UTC\n")
    r = run(env, extra={"SUSLIK_NO_TTY": "1"})
    assert "would run: apt-get" not in r.stdout and "Suslik setup 1.2.3: getting it onto this machine" in r.stdout


def test_without_a_code_on_a_finished_machine_it_shows_the_done_screen(env):
    env.state.mkdir(parents=True, exist_ok=True)
    (env.state / "result.json").write_text("{}")
    (env.tmp / "opt").mkdir(exist_ok=True)
    (env.tmp / "opt" / "VERSION").write_text("1.2.3\n")
    (env.tmp / "opt" / "scripts").mkdir()
    (env.tmp / "opt" / "scripts" / "setup_terminal.py").write_text("")
    r = run(env, extra={"SUSLIK_NO_TTY": "1"})
    assert r.returncode == 0 and "setup_terminal.py done" in r.stdout, r.stdout + r.stderr


def test_without_a_code_while_setup_runs_it_follows_it(env):
    (env.tmp / "opt").mkdir(exist_ok=True)
    (env.tmp / "opt" / "scripts").mkdir()
    (env.tmp / "opt" / "scripts" / "setup_terminal.py").write_text("")
    r = run(env, extra={"SUSLIK_NO_TTY": "1", "ACTIVE_UNITS": "suslik-setup"})
    assert r.returncode == 0 and "Setup is already running" in r.stdout and "setup_terminal.py follow" in r.stdout
    assert not (env.state / "progress").exists()


def test_two_arguments_are_refused(env):
    r = run(env, CODE, "extra")
    assert r.returncode == 2 and "usage" in r.stderr


def test_without_a_code_ssh_keys_only_when_the_answers_say_so(env):
    (env.tmp / "answers.env").write_text("OWNER_NAME=Alex\nAI_PROVIDER=claude-subscription\nOWNER_TZ=UTC\n")
    r = run(env, extra={"SUSLIK_NO_TTY": "1"})
    assert r.returncode == 0 and "sshd_config" not in r.stdout and "ssh: keys only" not in r.stdout
    (env.tmp / "answers.env").write_text("OWNER_NAME=Alex\nAI_PROVIDER=claude-subscription\nOWNER_TZ=UTC\nSSH_KEYS_ONLY=yes\n")
    r = run(env, extra={"SUSLIK_NO_TTY": "1", "SUSLIK_SSHD_DROPIN": str(env.tmp / "sshd" / "00-suslik.conf")})
    assert r.returncode == 0, r.stderr
    assert "ssh: keys only (password logins off)" in r.stdout
    # before Docker and the long install: a refusal stops setup before anything else changes
    assert progress(env).index("docker running") > progress(env).index("fetch done")


def test_harden_ssh_writes_keys_only_and_checks_sshd(env, tmp_path):
    """The function itself (not dry): the drop-in, then `sshd -T` must show the settings, or the step fails."""
    tpl = env.script.read_text()
    dropin = tmp_path / "sshd" / "00-suslik.conf"
    sshd = tmp_path / "bin" / "sshd"
    sshd.write_text('#!/bin/sh\ncase "$1" in -t) exit 0 ;; -T) printf "%s\\n" "${SSHD_T:-passwordauthentication no}" ;; esac\n')
    sshd.chmod(0o755)
    body = tpl[tpl.index("harden_ssh() {"):]
    body = body[:body.index("\n}\n") + 3]
    script = tmp_path / "h.sh"
    script.write_text("set -eu\nDRY=\nSSHD_DROPIN=%s\nfail_with() { echo \"FAIL: $1\"; exit 1; }\n%s\nharden_ssh\n" % (dropin, body))
    ok = "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin without-password"
    r = subprocess.run(["sh", str(script)], env={**env.env, "SSHD_T": ok}, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n" in dropin.read_text()
    r = subprocess.run(["sh", str(script)], env={**env.env, "SSHD_T": "passwordauthentication yes"}, capture_output=True, text=True)
    assert r.returncode == 1 and 'does not show "passwordauthentication no"' in r.stdout
