"""
test_uninstall.py – uninstall.sh against a temporary checkout copy with stub
`docker` and `docker-compose` commands that log their arguments: containers
come down first, then images and volumes are deleted only after their own
y/N answer, and only those of this checkout's Compose project and its service
plugins. A PTY on stdin answers the questions. No Docker needed.

Run:  .venv/bin/python tests/test_uninstall.py
"""

import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_failures = 0
_TMP = tempfile.TemporaryDirectory(prefix="nesti-uninstall-test-")
BASE = Path(_TMP.name)


def check(condition, message):
    global _failures
    print(("  ✓ " if condition else "  ✗ ") + message)
    if not condition:
        _failures += 1


# ---------------------------------------------------------------------------
# Checkout copy: compose file, .env, a registry with one service and one skills plugin, the plugin's sources.
ROOT = BASE / "nesti"
SHA = "a" * 40
PLUGIN_DIR = ROOT / ".private" / "plugins" / "packages" / "pr-reviewer" / SHA
PLUGIN_DIR.mkdir(parents=True)
(ROOT / "state" / "plugins").mkdir(parents=True)
shutil.copyfile(REPO / "uninstall.sh", ROOT / "uninstall.sh")
shutil.copyfile(REPO / "docker-compose.yml", ROOT / "docker-compose.yml")
(ROOT / ".env").write_text("NESTI_PROJECT_PATH=/srv/project\nDOCKER_SANDBOX_NODE_IMAGE=custom-node\n")
(ROOT / "state" / "plugins" / "registry.json").write_text(json.dumps({"version": 1, "packages": {
    "pr-reviewer": {"kind": "service", "sha": SHA, "service": {"project": "nesti-plugin-pr-reviewer"}},
    "ponytail": {"kind": "skills", "sha": "b" * 40, "service": None}}}))
(PLUGIN_DIR / "nesti-plugin.json").write_text(json.dumps({"name": "pr-reviewer", "compose": "compose.yml"}))
(PLUGIN_DIR / "compose.yml").write_text("name: nesti-plugin-pr-reviewer\n")

# `config --no-interpolate --format json` output, as Compose v2 prints it.
STUBS = BASE / "stubs"
STUBS.mkdir()
build = {"context": "."}
(STUBS / "config-docker-compose.yml.json").write_text(json.dumps({"name": "nesti", "services": {
    "nesti-orchestrator": {"build": build, "image": "nesti-orchestrator:latest"},
    "nesti-stats": {"build": build, "image": "nesti-orchestrator:latest"},
    "nesti-redis": {"image": "redis:8-alpine"},
    "nesti-mcp": {"build": build, "image": "nesti-mcp:latest"},
    "nesti-qdrant": {"image": "qdrant/qdrant:v1.19.1"},
    "nesti-sandbox-php": {"build": build, "image": "${DOCKER_SANDBOX_PHP_IMAGE:-nesti-sandbox-php}"},
    "nesti-sandbox-node": {"build": build, "image": "${DOCKER_SANDBOX_NODE_IMAGE:-nesti-sandbox-node}"},
    "nesti-sandbox-e2e": {"build": build, "image": "${DOCKER_SANDBOX_E2E_IMAGE:-nesti-sandbox-e2e}"},
    "nesti-sandbox-rust": {"build": build, "profiles": ["rust"],
                           "image": "${DOCKER_SANDBOX_RUST_IMAGE:-nesti-sandbox-rust}"}},
    "volumes": {"nesti_redis_data": {"name": "nesti_nesti_redis_data", "driver": "local"},
                "nesti_qdrant_data": {"name": "nesti_nesti_qdrant_data", "driver": "local"},
                "nesti_antigravity_data": {"name": "nesti_nesti_antigravity_data", "driver": "local"}}}))
(STUBS / "config-compose.yml.json").write_text(json.dumps({"name": "nesti-plugin-pr-reviewer", "services": {
    "reviewer": {"image": "nesti-pr-reviewer:${NESTI_PLUGIN_SHA:?run through nesti /plugin enable}"},
    "worker": {"build": build},
    "cache": {"image": "redis:7"}},
    "volumes": {"cache": {}, "shared": {"external": True, "name": "shared"}}}))

FAKEBIN = BASE / "bin"
FAKEBIN.mkdir()
(FAKEBIN / "docker").write_text("""#!/bin/sh
echo "docker $*" >> "$DOCKER_LOG"
case "$1" in
    ps) [ "$4" = label=com.docker.compose.project=nesti-plugin-pr-reviewer ] && echo plugin-cid ;;
    images) printf '%s\\n' $DOCKER_IMAGES ;;
    rmi) case " $DOCKER_RMI_FAIL " in *" $2 "*) echo "image is being used" >&2; exit 1 ;; esac ;;
    volume)
        # DOCKER_VOLUMES: project/key=name; `ls` filters on both the project and the volume label.
        if [ "$2" = ls ]; then
            for pair in $DOCKER_VOLUMES; do
                spec=${pair%%=*}
                [ "label=com.docker.compose.project=${spec%%/*}" = "$5" ] \\
                    && [ "label=com.docker.compose.volume=${spec#*/}" = "$7" ] && echo "${pair#*=}"
            done
        fi
        # DOCKER_NAMED_VOLUMES: volumes created outside Compose; `inspect` fails for any other name.
        if [ "$2" = inspect ]; then
            case " $DOCKER_NAMED_VOLUMES " in *" $3 "*) ;; *) exit 1 ;; esac
        fi ;;
esac
exit 0
""")
(FAKEBIN / "docker-compose").write_text("""#!/bin/sh
echo "compose $* in $(pwd)" >> "$DOCKER_LOG"
# Answers only with the rust profile active: uninstall.sh must not rely on Compose listing an inactive one.
[ "$3" = config ] && [ "$COMPOSE_PROFILES" = rust ] && cat "$STUB_DIR/config-$(basename "$2").json"
exit 0
""")
for stub in ("docker", "docker-compose"):
    (FAKEBIN / stub).chmod(0o755)

DOCKER_LOG = BASE / "docker.log"
DOWN = "compose -f docker-compose.yml down in %s" % ROOT
LOCAL_IMAGES = ("nesti-orchestrator:latest nesti-mcp:latest nesti-sandbox-php:latest nesti-sandbox-node:latest "
                "nesti-sandbox-rust:latest "
                "custom-node:latest nesti-pr-reviewer:%s nesti-pr-reviewer:old nesti-plugin-pr-reviewer-worker:latest "
                "redis:8-alpine redis:7 qdrant/qdrant:v1.19.1 other-app:latest <none>:<none>" % SHA)
EXPECTED_IMAGES = sorted(["nesti-orchestrator:latest", "nesti-mcp:latest", "nesti-sandbox-php:latest",
                          "nesti-sandbox-rust:latest",
                          "custom-node:latest", "nesti-pr-reviewer:%s" % SHA, "nesti-pr-reviewer:old",
                          "nesti-plugin-pr-reviewer-worker:latest"])
FOREIGN_IMAGES = ("redis:8-alpine", "redis:7", "qdrant/qdrant:v1.19.1", "other-app:latest", "nesti-sandbox-node:latest",
                  "nesti-sandbox-e2e")
EXPECTED_VOLUMES = sorted(["nesti_nesti_redis_data", "nesti_nesti_qdrant_data", "nesti_nesti_antigravity_data",
                           "nesti-plugin-pr-reviewer_cache", "nesti-playwright-browsers"])
ENV = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "COMPOSE_PROJECT_NAME") and not k.startswith("DOCKER_")}
ENV.update({"PATH": "%s:%s" % (FAKEBIN, ENV["PATH"]), "DOCKER_LOG": str(DOCKER_LOG), "STUB_DIR": str(STUBS),
            "DOCKER_IMAGES": LOCAL_IMAGES, "DOCKER_RMI_FAIL": "", "DOCKER_NAMED_VOLUMES": "nesti-playwright-browsers",
            "DOCKER_VOLUMES": " ".join(["nesti/nesti_redis_data=nesti_nesti_redis_data",
                                        "nesti/nesti_qdrant_data=nesti_nesti_qdrant_data",
                                        "nesti/nesti_antigravity_data=nesti_nesti_antigravity_data",
                                        # same project name, but not declared by this compose file
                                        "nesti/state_data=nesti_nesti_state_data",
                                        "nesti-plugin-pr-reviewer/cache=nesti-plugin-pr-reviewer_cache",
                                        "nesti-plugin-pr-reviewer/shared=shared",
                                        "other/redis_data=other_redis_data"])})
FOREIGN_VOLUMES = ("nesti_nesti_state_data", "shared", "other_redis_data")


def uninstall(answers=None, *args, **extra):
    """Run uninstall.sh; answers go through a PTY on stdin, None means no terminal. → (code, output, docker log)."""
    DOCKER_LOG.write_text("")
    argv = ["bash", str(ROOT / "uninstall.sh"), *args]
    if answers is None:
        result = subprocess.run(argv, env=dict(ENV, **extra), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, timeout=30)
        return result.returncode, result.stdout, DOCKER_LOG.read_text().splitlines()
    master, slave = pty.openpty()
    try:
        os.write(master, answers.encode())
        with subprocess.Popen(argv, env=dict(ENV, **extra), stdin=slave, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as proc:
            output, _ = proc.communicate(timeout=30)
        return proc.returncode, output, DOCKER_LOG.read_text().splitlines()
    finally:
        os.close(slave)
        os.close(master)


def removed(log, command):
    prefix = "docker %s " % command
    return sorted(line[len(prefix):] for line in log if line.startswith(prefix))


# ---------------------------------------------------------------------------
print("[1] Syntax and help")
check(subprocess.run(["bash", "-n", str(REPO / "uninstall.sh")]).returncode == 0, "bash -n uninstall.sh")
code, out, log = uninstall(None, "--help")
check(code == 0 and "Usage: ./uninstall.sh" in out and not log, "--help: usage, exit 0, no Docker call")
code, out, log = uninstall(None, "--bogus")
check(code == 2 and not log, "unknown argument: exit 2, no Docker call")

# ---------------------------------------------------------------------------
print("\n[2] No to the images: containers removed, images and volumes kept")
code, out, log = uninstall("n\n")
check(code == 0, "exit 0" if code == 0 else "exit %d: %s" % (code, out[-400:]))
check(DOWN in log and "docker rm -f plugin-cid" in log,
      "this checkout's compose down (same compose file) and the service plugin's labelled containers removed")
check(log.index(DOWN) < log.index("docker images --format {{.Repository}}:{{.Tag}}"),
      "images are listed after the containers are gone")
check(not any("ponytail" in line for line in log), "the skills plugin has no containers to remove")
check(all("  %s\n" % ref in out for ref in EXPECTED_IMAGES), "every Nesti-built and plugin-built image listed")
check(not any(ref in out for ref in FOREIGN_IMAGES), "upstream, unrelated, overridden and absent images not listed")
check(not removed(log, "rmi") and not removed(log, "volume rm") and "Volumes:    kept" in out,
      "nothing deleted, volumes not even asked")

# ---------------------------------------------------------------------------
print("\n[3] Yes to the images, No to the volumes")
code, out, log = uninstall("y\nn\n")
check(code == 0 and removed(log, "rmi") == EXPECTED_IMAGES, "rmi of exactly the listed images: %s" % removed(log, "rmi"))
check(all("  %s\n" % volume in out for volume in EXPECTED_VOLUMES)
      and not any("  %s\n" % volume in out for volume in FOREIGN_VOLUMES),
      "declared volumes listed; an undeclared volume under the same project name, an external and an unrelated one not")
check(not removed(log, "volume rm") and "Volumes:    kept" in out, "No keeps the volumes")

# ---------------------------------------------------------------------------
print("\n[4] Yes to both")
code, out, log = uninstall("y\ny\n")
check(code == 0 and removed(log, "volume rm") == EXPECTED_VOLUMES,
      "volume rm of exactly this project's and the plugin's volumes: %s" % removed(log, "volume rm"))
check("issue history" in out and "OAuth tokens" in out and "documentation index" in out,
      "the volume question explains what the Redis and Qdrant volumes hold")
check("Images:     8 deleted" in out and "Volumes:    5 deleted" in out, "summary counts the deletions")

# ---------------------------------------------------------------------------
print("\n[5] A failing rmi does not stop the others")
code, out, log = uninstall("y\nn\n", DOCKER_RMI_FAIL="nesti-mcp:latest")
check(code == 1 and removed(log, "rmi") == EXPECTED_IMAGES and "Could not delete image nesti-mcp:latest" in out
      and "7 deleted, 1 could not be deleted" in out, "every image attempted, the failure reported, exit 1")

# ---------------------------------------------------------------------------
print("\n[6] No terminal: both questions answered No")
code, out, log = uninstall(None)
check(code == 0 and DOWN in log and not removed(log, "rmi") and not removed(log, "volume rm"),
      "containers removed, nothing else deleted")

# ---------------------------------------------------------------------------
print("\n[7] No Nesti images: the volume question still comes")
code, out, log = uninstall("y\n", DOCKER_IMAGES="redis:8-alpine other-app:latest")
check(code == 0 and "No Nesti images found." in out and not removed(log, "rmi")
      and removed(log, "volume rm") == EXPECTED_VOLUMES, "no image question; volumes deleted on Yes")

# ---------------------------------------------------------------------------
print("\n[8] Compose v1 (no JSON config): stops before anything is removed")
V1_STUBS = BASE / "v1-stubs"
V1_STUBS.mkdir()
(V1_STUBS / "config-docker-compose.yml.json").write_text("services:\n  nesti-redis: {}\n")
code, out, log = uninstall(None, STUB_DIR=str(V1_STUBS))
check(code == 1 and "Compose v2 is required" in out and "Traceback" not in out and DOWN not in log,
      "clear message, no traceback, no compose down")

print("\n%s" % ("All checks passed." if not _failures else "%d check(s) FAILED." % _failures))
_TMP.cleanup()
sys.exit(1 if _failures else 0)
