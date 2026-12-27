#!/usr/bin/env bash
# Nesti uninstaller: removes this checkout's containers and its plugin containers, then offers its images and volumes.
set -Eeuo pipefail

STEP="start"
trap 'echo "uninstall.sh: failed during: $STEP (line $LINENO)" >&2' ERR

usage() {
    cat <<'EOF'
Usage: ./uninstall.sh [--help]

Removes the containers of this Nesti checkout (docker compose down, volumes kept)
and of its service plugins. Then it lists the images Nesti built and asks before
deleting them; after that it lists Nesti's volumes and asks again.
Without a terminal on stdin both questions are answered No.

.env, state/, .private/, logs/, .venv and the nesti launcher are left in place.

  --help  show this help
EOF
}

for arg in "$@"; do
    case "$arg" in
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

cd "$(dirname "$(readlink -f "$0")")"
INTERACTIVE=0
if [ -t 0 ]; then INTERACTIVE=1; fi

die() { echo "uninstall.sh: $*" >&2; exit 1; }

# yes_no "Question" → status 0 for yes; the default is No, and non-TTY runs take it.
yes_no() {
    local answer=""
    if [ "$INTERACTIVE" -eq 1 ]; then
        read -r -p "$1 [y/N]: " answer || answer=""
    fi
    [[ "$answer" =~ ^[Yy] ]]
}

# --- 1. Prerequisites --------------------------------------------------------
STEP="prerequisites"
command -v docker >/dev/null 2>&1 || die "Docker is required."
docker info >/dev/null 2>&1 || die "'docker info' failed: start Docker or add your user to the docker group."
if command -v docker-compose >/dev/null 2>&1; then
    COMPOSE=(docker-compose)
elif docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
else
    die "neither 'docker-compose' nor 'docker compose' is available."
fi
# Host Python (install.sh's order): active venv, then ./.venv, then PATH.
use_python() { [ -n "$1" ] && "$@" -c 'import sys; sys.exit(sys.version_info < (3, 6))' </dev/null >/dev/null 2>&1 && PYTHON=("$@"); }
use_python "${VIRTUAL_ENV:+$VIRTUAL_ENV/Scripts/python.exe}" || use_python "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
    || use_python "$PWD/.venv/Scripts/python.exe" || use_python "$PWD/.venv/bin/python" \
    || use_python python3 || use_python python || use_python py -3 \
    || die "no working Python 3 found (tried \$VIRTUAL_ENV, .venv, python3, python, py -3)."

# --- 2. What belongs to this checkout -----------------------------------------
STEP="compose config"
# Tab-separated lines: C <compose project>, I <image ref>, P <plugin project>, R <plugin image repository>,
# V <compose project> <volume key> for each volume a compose file declares (external ones excluded).
TARGETS=$("${PYTHON[@]}" - "${COMPOSE[@]}" <<'PY'
import json, os, re, subprocess, sys

compose = sys.argv[1:]
VAR = re.compile(r"\$(?:\{(\w+)(?:(:?-)([^}]*))?\}|(\w+))")


def config(cwd, compose_file):
    """The Compose model without interpolation (Compose v2), like nesti_plugins.Docker.config, with the
    services of the rust profile."""
    proc = subprocess.run(compose + ["-f", compose_file, "config", "--no-interpolate", "--format", "json"], cwd=cwd,
                          env=dict(os.environ, COMPOSE_PROFILES="rust"), stdout=subprocess.PIPE,
                          universal_newlines=True)
    if proc.returncode:
        sys.exit("docker compose config failed for %s" % os.path.join(cwd, compose_file))
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        sys.exit("docker compose config did not print JSON (Compose v2 is required)")
    if not isinstance(data, dict):
        sys.exit("docker compose config did not print a JSON object")
    return data


def declared_volumes(project, model):
    for key, volume in sorted((model.get("volumes") or {}).items()):
        if not (volume or {}).get("external"):
            print("V\t%s\t%s" % (project, key))


def dotenv(path):
    values = {}
    if os.path.isfile(path):
        for line in open(path, encoding="utf-8"):
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#") and key not in values:
                value = value.strip()
                if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                values[key.strip()] = value
    return values


def resolve(text, values):
    """Compose's ${VAR}, ${VAR:-default}, ${VAR-default} and $VAR; None for ${VAR:?err} and ${VAR:+alt}."""
    if re.search(r"\$\{\w+:?[?+]", text):
        return None

    def sub(match):
        value = values.get(match.group(1) or match.group(4))
        if match.group(2) == ":-" and not value or match.group(2) == "-" and value is None:
            return match.group(3)
        return value or ""
    return VAR.sub(sub, text)


def split_tag(image):
    """(repository, tag); tag is '' when absent. A registry port is part of the repository."""
    slash = image.rfind("/")
    colon = image.rfind(":")
    return (image[:colon], image[colon + 1:]) if colon > slash else (image, "")


values = dict(dotenv(".env"))
values.update(os.environ)
main = config(".", "docker-compose.yml")
print("C\t%s" % main["name"])
for name, service in (main.get("services") or {}).items():
    if service.get("build"):
        image = resolve(service.get("image") or "%s-%s" % (main["name"], name), values)
        if image:
            repository, tag = split_tag(image)
            print("I\t%s:%s" % (repository, tag or "latest"))
declared_volumes(main["name"], main)

registry = os.path.join("state", "plugins", "registry.json")
packages = json.load(open(registry, encoding="utf-8")).get("packages", {}) if os.path.isfile(registry) else {}
for name, record in sorted(packages.items()):
    if record.get("kind") != "service" or not record.get("service"):
        continue
    project = record["service"]["project"]
    print("P\t%s" % project)
    source = os.path.join(".private", "plugins", "packages", name, record.get("sha") or "")
    manifest = os.path.join(source, "nesti-plugin.json")
    if not os.path.isfile(manifest):
        continue
    compose_file = json.load(open(manifest, encoding="utf-8")).get("compose")
    if not compose_file or not os.path.isfile(os.path.join(source, compose_file)):
        continue
    model = config(source, compose_file)
    declared_volumes(project, model)
    for sname, service in (model.get("services") or {}).items():
        image = service.get("image") or "%s-%s" % (project, sname)
        # Images the plugin builds itself: a build section, or the per-revision tag Nesti hands to its prepare step.
        if not service.get("build") and not re.search(r"\$\{NESTI_PLUGIN_SHA\b", image):
            continue
        head = image.split("$", 1)[0]
        repository = split_tag(head)[0]
        # Every tag of the repository counts, so a variable may only appear in the tag.
        if repository and (repository != head or "$" not in image):
            print("R\t%s" % repository)
PY
)

PROJECT="" IMAGE_REFS="" PLUGIN_PROJECTS="" PLUGIN_REPOS="" VOLUME_KEYS=""
while IFS=$'\t' read -r kind value key; do
    case $kind in
        C) PROJECT=$value ;;
        I) IMAGE_REFS+="$value"$'\n' ;;
        P) PLUGIN_PROJECTS+="$value"$'\n' ;;
        R) PLUGIN_REPOS+="$value"$'\n' ;;
        V) VOLUME_KEYS+="$value"$'\t'"$key"$'\n' ;;
    esac
done <<<"$TARGETS"

# --- 3. Containers -------------------------------------------------------------
STEP="compose down"
echo "Removing the containers of Compose project $PROJECT..."
"${COMPOSE[@]}" -f docker-compose.yml down
STEP="plugin containers"
for plugin in $PLUGIN_PROJECTS; do
    # A plugin's compose file needs its settings; its containers carry the project label.
    ids=$(docker ps -aq --filter "label=com.docker.compose.project=$plugin")
    if [ -n "$ids" ]; then
        echo "Removing the containers of plugin project $plugin..."
        # shellcheck disable=SC2086
        docker rm -f $ids >/dev/null
    fi
done

# --- 4. Images -----------------------------------------------------------------
STEP="images"
FAILED=0
has_line() { case $'\n'"$1" in *$'\n'"$2"$'\n'*) return 0 ;; esac; return 1; }
LOCAL_IMAGES=$(docker images --format '{{.Repository}}:{{.Tag}}')$'\n'
IMAGES=""
for ref in $IMAGE_REFS; do
    if has_line "$LOCAL_IMAGES" "$ref" && ! has_line "$IMAGES" "$ref"; then IMAGES+="$ref"$'\n'; fi
done
while IFS= read -r ref; do
    [ -n "$ref" ] && [ "${ref##*:}" != "<none>" ] || continue
    if has_line "$PLUGIN_REPOS" "${ref%:*}" && ! has_line "$IMAGES" "$ref"; then IMAGES+="$ref"$'\n'; fi
done <<<"$LOCAL_IMAGES"

IMAGE_RESULT="none found"
ASK_VOLUMES=1
if [ -z "$IMAGES" ]; then
    echo "No Nesti images found."
else
    echo "Nesti images on this host:"
    printf '  %s\n' $IMAGES
    if yes_no "Delete these images?"; then
        deleted=0 failed=0
        for ref in $IMAGES; do
            if docker rmi "$ref" >/dev/null; then
                deleted=$((deleted + 1))
            else
                echo "Could not delete image $ref (still in use?)." >&2
                failed=$((failed + 1))
            fi
        done
        FAILED=$((FAILED + failed))
        IMAGE_RESULT="$deleted deleted"
        [ "$failed" -eq 0 ] || IMAGE_RESULT+=", $failed could not be deleted"
    else
        IMAGE_RESULT="kept"
        ASK_VOLUMES=0
    fi
fi

# --- 5. Volumes ----------------------------------------------------------------
STEP="volumes"
VOLUME_RESULT="kept"
if [ "$ASK_VOLUMES" -eq 1 ]; then
    VOLUMES=""
    # Both labels: the project label alone also matches another stack that shares the project name.
    while IFS=$'\t' read -r project key; do
        [ -n "$project" ] || continue
        VOLUMES+=$(docker volume ls -q --filter "label=com.docker.compose.project=$project" \
            --filter "label=com.docker.compose.volume=$key")$'\n'
    done <<<"$VOLUME_KEYS"
    # Created by FrontendRunner at run time, not by Compose, so it carries no Compose labels.
    if docker volume inspect nesti-playwright-browsers >/dev/null 2>&1; then
        VOLUMES+=$'nesti-playwright-browsers\n'
    fi
    VOLUMES=$(printf '%s' "$VOLUMES" | sed '/^$/d')
    if [ -z "$VOLUMES" ]; then
        echo "No Nesti volumes found."
        VOLUME_RESULT="none found"
    else
        echo "Nesti volumes on this host:"
        printf '  %s\n' $VOLUMES
        echo "Deleting the Redis volume deletes the issue history of every project (conversation history),"
        echo "usage statistics, the solution cache and provider logins (OAuth tokens, provider priority)."
        echo "The Qdrant volume holds the documentation index; the next install rebuilds it."
        echo "The Antigravity volume holds the agy CLI and its Google sign-in."
        echo "The Playwright volume caches downloaded browsers; the next E2E run refills it."
        if yes_no "Delete these volumes?"; then
            deleted=0 failed=0
            for volume in $VOLUMES; do
                if docker volume rm "$volume" >/dev/null; then
                    deleted=$((deleted + 1))
                else
                    echo "Could not delete volume $volume." >&2
                    failed=$((failed + 1))
                fi
            done
            FAILED=$((FAILED + failed))
            VOLUME_RESULT="$deleted deleted"
            [ "$failed" -eq 0 ] || VOLUME_RESULT+=", $failed could not be deleted"
        fi
    fi
fi

# --- 6. Summary ----------------------------------------------------------------
STEP="summary"
echo
echo "Nesti uninstall finished."
projects="Compose project $PROJECT"
for plugin in $PLUGIN_PROJECTS; do projects+=", $plugin"; done
echo "  Containers: removed ($projects)"
echo "  Images:     $IMAGE_RESULT"
echo "  Volumes:    $VOLUME_RESULT"
echo "  .env, state/, .private/, logs/, .venv and the nesti launcher are left in place."
[ "$FAILED" -eq 0 ] || exit 1
