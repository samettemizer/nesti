#!/usr/bin/env bash
# Nesti setup wizard: .env, forge check, project checkout, containers, provider logins, interactive menu.
set -Eeuo pipefail

STEP="start"
trap 'echo "install.sh: failed during: $STEP (line $LINENO)" >&2' ERR

usage() {
    cat <<'EOF'
Usage: ./install.sh [--yes] [--help]

Configures Nesti for one GitLab project or GitHub repository and starts its containers.

  --yes   take every default without prompting (defaults come from the
          environment variable of the same name, then .env, then .env.example)
  --help  show this help

Windows: run in Git Bash with Docker Desktop's WSL 2 Linux engine.
Checkout paths accept C:/..., C:\..., or /c/...; containers use the
equivalent /run/desktop/mnt/host/c/... path, saved in .env.
The Windows launcher preserves Docker arguments in new shell sessions.
install.sh also adds ~/.local/bin to the Windows user Path for the launcher.

Examples (non-interactive):
  NESTI_FORGE=gitlab NESTI_GITLAB_TOKEN=... NESTI_GITLAB_REPOSITORY=group/project ./install.sh --yes
  NESTI_FORGE=github NESTI_GITHUB_TOKEN=... NESTI_GITHUB_REPOSITORY=owner/repo ./install.sh --yes
  NESTI_BACKEND=rust NESTI_FORGE=github NESTI_GITHUB_TOKEN=... NESTI_GITHUB_REPOSITORY=owner/repo ./install.sh --yes
EOF
}

YES=0
for arg in "$@"; do
    case "$arg" in
        --yes) YES=1 ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

cd "$(dirname "$(readlink -f "$0")")"
ENV_FILE=.env
# winget package installed when Python 3 is missing on Windows; bump the version here.
WINGET_PYTHON_ID=Python.Python.3.13
INTERACTIVE=0
if [ "$YES" -eq 0 ] && [ -t 0 ]; then INTERACTIVE=1; fi

die() { echo "install.sh: $*" >&2; exit 1; }

SYSTEM=$(uname -s)
WINDOWS=0
case "$SYSTEM" in
    MINGW*|MSYS*)
        WINDOWS=1
        # Docker arguments and saved Linux paths must bypass Git Bash conversion; host Python
        # prints UTF-8 into pipes (file_get reads back a non-ASCII NESTI_PROJECT_PATH).
        export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' PYTHONUTF8=1
        export MSYS2_ENV_CONV_EXCL="${MSYS2_ENV_CONV_EXCL:+$MSYS2_ENV_CONV_EXCL;}NESTI_ENV_VALUE;NESTI_PROJECT_PATH"
        ;;
esac

# --- 1. Prerequisites --------------------------------------------------------
STEP="prerequisites"
command -v docker >/dev/null 2>&1 || die "Docker is required. Install Docker (Windows: Docker Desktop with the WSL 2 engine) and re-run ./install.sh."
for bin in git curl; do
    # --version, not command -v: macOS ships a /usr/bin/git stub until the Command Line Tools are installed.
    "$bin" --version >/dev/null 2>&1 || {
        [ "$SYSTEM" != Darwin ] || die "'$bin' is required but not usable: install the Xcode Command Line Tools (xcode-select --install) and re-run ./install.sh."
        die "'$bin' is required but not installed."
    }
done
# Host Python: active venv, then ./.venv, then PATH, then the
use_python() { [ -n "$1" ] && "$@" -c 'import sys; sys.exit(sys.version_info < (3, 6))' </dev/null >/dev/null 2>&1 && PYTHON=("$@"); }
find_python() {
    use_python "${VIRTUAL_ENV:+$VIRTUAL_ENV/Scripts/python.exe}" || use_python "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
        || use_python "$PWD/.venv/Scripts/python.exe" || use_python "$PWD/.venv/bin/python" \
        || use_python python3 || use_python python || use_python py -3
}
python_missing() { die "no working Python 3 found (tried \$VIRTUAL_ENV, .venv, python3, python, py -3)$1. Install Python 3 (Windows: https://www.python.org/downloads/; macOS: xcode-select --install or https://www.python.org/downloads/macos/) or create .venv; on Windows, turn off the Store 'App execution aliases' for python.exe/python3.exe."; }
# Installs Python 3 with winget (Windows) or the system package manager (Linux, as root or via sudo).
install_python() {
    local tool="" candidate sudo="" version=${WINGET_PYTHON_ID#Python.Python.}
    if [ "$WINDOWS" -eq 1 ]; then
        command -v winget >/dev/null 2>&1 && tool=winget
    else
        for candidate in apt-get dnf yum zypper pacman apk; do
            if command -v "$candidate" >/dev/null 2>&1; then tool=$candidate; break; fi
        done
        [ "$(id -u)" -eq 0 ] || sudo=sudo
    fi
    [ -n "$tool" ] || python_missing " and no supported installer (winget, apt-get, dnf, yum, zypper, pacman, apk) was found"
    [ -z "$sudo" ] || command -v sudo >/dev/null 2>&1 || python_missing "; installing it with $tool needs root or sudo"
    echo "Python 3 not found; installing it with $tool..."
    case $tool in
        winget) winget install -e --id "$WINGET_PYTHON_ID" --scope user --silent --accept-package-agreements --accept-source-agreements ;;
        apt-get) $sudo apt-get update && $sudo apt-get install -y python3 python3-venv ;;
        dnf|yum) $sudo "$tool" install -y python3 ;;
        zypper) $sudo zypper --non-interactive install python3 ;;
        pacman) $sudo pacman -S --needed --noconfirm python ;;
        apk) $sudo apk add python3 ;;
    esac || python_missing "; installing it with $tool failed"
    # This shell's PATH predates a winget install, so also try its per-user folder.
    find_python || { [ "$tool" = winget ] && use_python "$(cygpath -u "$LOCALAPPDATA")/Programs/Python/Python${version//./}/python.exe"; } \
        || python_missing "; $tool installed it, but it is not usable yet (open a new shell and re-run ./install.sh)"
}
find_python || install_python
docker info >/dev/null 2>&1 || die "'docker info' failed: start Docker or add your user to the docker group."
if command -v docker-compose >/dev/null 2>&1; then
    COMPOSE=(docker-compose)
elif docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
else
    die "neither 'docker-compose' nor 'docker compose' is available."
fi

# --- 2. .env helpers -----------------------------------------------------------
STEP=".env"
# Prints the value of the first KEY= line of FILE (empty when absent).
file_get() {
    [ -f "$2" ] || return 0
    "${PYTHON[@]}" - "$2" "$1" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
m = re.search(rf"^{re.escape(sys.argv[2])}=(.*)$", text, re.M)
sys.stdout.write(m.group(1) if m else "")  # no newline
PY
}

# Replaces the first KEY= line of .env, else appends it; the value travels in the environment.
env_set() {
    NESTI_ENV_VALUE="$2" "${PYTHON[@]}" - "$ENV_FILE" "$1" <<'PY'
import os, re, sys
path, key, value = sys.argv[1], sys.argv[2], os.environ["NESTI_ENV_VALUE"]
text = open(path, encoding="utf-8").read()
pattern = re.compile(rf"^{re.escape(key)}=.*$", re.M)
if pattern.search(text):
    text = pattern.sub(lambda _: f"{key}={value}", text, count=1)
else:
    text = text.rstrip("\n") + f"\n{key}={value}\n"
open(path, "w", encoding="utf-8", newline="\n").write(text)
PY
}

# Default for KEY: environment variable, then .env, then .env.example; placeholders fall through to empty.
default_for() {
    local key=$1 value
    value=${!key-}
    is_placeholder "$key" "$value" && value=$(file_get "$key" "$ENV_FILE")
    is_placeholder "$key" "$value" && value=$(file_get "$key" .env.example)
    is_placeholder "$key" "$value" && value=""
    printf '%s' "$value"
}

# is_placeholder KEY VALUE: empty for any key; the old sample host for NESTI_GITLAB_URL; github.com's
# public URLs for the GitHub Enterprise URL keys;
# a your_* sample only for secrets and the Telegram chat id (real names may start with your_).
is_placeholder() {
    [ -n "$2" ] || return 0
    case $1 in
        NESTI_GITLAB_URL) [ "${2%/}" = https://gitlab.yourdomain.com ] ;;
        NESTI_GITHUB_URL) [ "${2%/}" = https://github.com ] ;;
        NESTI_GITHUB_API_URL) [ "${2%/}" = https://api.github.com ] ;;
        *_TOKEN|*_API_KEY|TELEGRAM_CHAT_ID) [[ "$2" == your_* ]] ;;
        *) return 1 ;;
    esac
}

# ask KEY "Prompt" [validator] → sets REPLY_VALUE; re-asks interactively, dies with --yes.
ask() {
    local key=$1 prompt=$2 validator=${3:-} def value
    def=$(default_for "$key")
    while :; do
        if [ "$INTERACTIVE" -eq 1 ]; then
            read -r -p "$prompt [$def]: " value || value=""
            value=${value:-$def}
        else
            value=$def
        fi
        if [ -z "$validator" ] || "$validator" "$value"; then
            REPLY_VALUE=$value
            return 0
        fi
        [ "$INTERACTIVE" -eq 1 ] || die "invalid $key: '$value'"
    done
}

# ask_secret KEY "Prompt" [required] → sets REPLY_VALUE; Enter keeps the current value.
ask_secret() {
    local key=$1 prompt=$2 required=${3:-} current value state
    current=$(default_for "$key")
    while :; do
        value=""
        if [ "$INTERACTIVE" -eq 1 ]; then
            if is_placeholder "$key" "$current"; then state="not set"; else state="set, Enter keeps it"; fi
            read -r -s -p "$prompt ($state): " value || value=""
            echo
        fi
        value=${value:-$current}
        if [ -z "$required" ] || ! is_placeholder "$key" "$value"; then
            REPLY_VALUE=$value
            return 0
        fi
        [ "$INTERACTIVE" -eq 1 ] || die "$key is required (set it in the environment or .env)."
    done
}

# yes_no "Question" y|n → status 0 for yes; --yes and non-TTY runs take the default.
yes_no() {
    local answer hint="y/N"
    [ "$2" = y ] && hint="Y/n"
    if [ "$INTERACTIVE" -eq 1 ]; then
        read -r -p "$1 [$hint]: " answer || answer=""
    fi
    answer=${answer:-$2}
    [[ "$answer" =~ ^[Yy] ]]
}

valid_url() { [[ "$1" =~ ^https?://[^/[:space:]]+ ]]; }
valid_project() { [[ "$1" =~ ^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)+$ ]]; }
valid_repository() { [[ "$1" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || { echo "  must be owner/repo" >&2; return 1; }; }
valid_forge() { case $1 in github|github-enterprise|gitlab) ;; *) echo "  choose github, github-enterprise or gitlab" >&2; return 1 ;; esac; }
valid_nonempty() { [ -n "$1" ]; }
# 1/api → api, 2/spa → spa (NESTI_APP_MODE); prints nothing for any other answer.
app_mode_value() { case $1 in 1|api) printf api ;; 2|spa) printf spa ;; esac; }
valid_app_mode() { [ -n "$(app_mode_value "$1")" ] || { echo "  choose 1 or 2" >&2; return 1; }; }
# 1/primevue → primevue, 2/react-mantine → react-mantine (NESTI_FRONTEND); prints nothing otherwise.
frontend_value() { case $1 in 1|primevue) printf primevue ;; 2|react-mantine) printf react-mantine ;; esac; }
valid_frontend() { [ -n "$(frontend_value "$1")" ] || { echo "  choose 1 or 2" >&2; return 1; }; }
# 1/php → php, 2/rust → rust (NESTI_BACKEND); prints nothing otherwise.
backend_value() { case $1 in 1|php) printf php ;; 2|rust) printf rust ;; esac; }
valid_backend() { [ -n "$(backend_value "$1")" ] || { echo "  choose 1 or 2" >&2; return 1; }; }
# Convert saved Docker Desktop paths back to local paths when re-running setup.
local_project_path() {
    if [ "$WINDOWS" -eq 1 ]; then
        cygpath -m -- "${1#/run/desktop/mnt/host}"
    else
        printf '%s\n' "$1"
    fi
}
valid_path() {
    local path
    path=$(local_project_path "$1") || return 1
    if [ "$WINDOWS" -eq 1 ]; then
        [[ "$path" == [A-Za-z]:/* ]] || { echo "  must be an absolute local drive path (C:/... or /c/...)" >&2; return 1; }
    else
        [[ "$path" == /* ]] || { echo "  must be an absolute path" >&2; return 1; }
    fi
    [ ! -L "$path" ] || { echo "  must not be a symlink" >&2; return 1; }
    [ ! -e "$path" ] || [ -d "$path" ] || { echo "  exists and is not a directory" >&2; return 1; }
}

if [ ! -f "$ENV_FILE" ]; then
    cp .env.example "$ENV_FILE"
    echo "Created .env from .env.example."
fi
chmod 600 "$ENV_FILE"
# Old setting names move to the current ones before their values become defaults (nesti update does the same).
"${PYTHON[@]}" scripts/nesti_update.py migrate-env

# --- 3. Prompts ----------------------------------------------------------------
STEP="prompts"
# Forge choice default: the environment, else the saved forge, else .env.example's github
# (github-enterprise when the saved GitHub URLs are not github.com's).
if [ -z "${NESTI_FORGE-}" ]; then
    NESTI_FORGE=$(default_for NESTI_FORGE)
    if [ "$NESTI_FORGE" = github ] && { [ -n "$(default_for NESTI_GITHUB_URL)" ] || [ -n "$(default_for NESTI_GITHUB_API_URL)" ]; }; then
        NESTI_FORGE=github-enterprise
    fi
fi
ask NESTI_FORGE "Forge (github, github-enterprise or gitlab)" valid_forge
FORGE_CHOICE=$REPLY_VALUE
# github-enterprise is an installer choice only; .env and the runtime know github.
NESTI_FORGE=${FORGE_CHOICE%-enterprise}
if [ "$NESTI_FORGE" = github ]; then
    FORGE_NAME=GitHub
    if [ "$FORGE_CHOICE" = github ]; then
        NESTI_GITHUB_URL=https://github.com
        NESTI_GITHUB_API_URL=https://api.github.com
    else
        ask NESTI_GITHUB_URL "GitHub Enterprise URL (e.g. https://github.example.com)" valid_url
        NESTI_GITHUB_URL=${REPLY_VALUE%/}
        ask NESTI_GITHUB_API_URL "GitHub Enterprise API URL (e.g. https://github.example.com/api/v3)" valid_url
        NESTI_GITHUB_API_URL=${REPLY_VALUE%/}
    fi
    ask_secret NESTI_GITHUB_TOKEN "GitHub token (fine-grained PAT of Nesti's bot account)" required
    NESTI_GITHUB_TOKEN=$REPLY_VALUE
    ask NESTI_GITHUB_REPOSITORY "GitHub repository (owner/repo)" valid_repository
    NESTI_GITHUB_REPOSITORY=$REPLY_VALUE
    ask NESTI_GITHUB_DEFAULT_BRANCH "Default branch" valid_nonempty
    NESTI_GITHUB_DEFAULT_BRANCH=$REPLY_VALUE
    DEFAULT_BRANCH=$NESTI_GITHUB_DEFAULT_BRANCH
    REPO_PATH=$NESTI_GITHUB_REPOSITORY
    PROJECT_URL="$NESTI_GITHUB_URL/$NESTI_GITHUB_REPOSITORY"
else
    FORGE_NAME=GitLab
    ask NESTI_GITLAB_URL "GitLab URL (e.g. https://gitlab.com or https://gitlab.yourdomain.com)" valid_url
    NESTI_GITLAB_URL=${REPLY_VALUE%/}
    ask_secret NESTI_GITLAB_TOKEN "GitLab token (api scope)" required
    NESTI_GITLAB_TOKEN=$REPLY_VALUE
    ask NESTI_GITLAB_REPOSITORY "GitLab project path (namespace/project)" valid_project
    NESTI_GITLAB_REPOSITORY=$REPLY_VALUE
    ask NESTI_GITLAB_DEFAULT_BRANCH "Default branch" valid_nonempty
    NESTI_GITLAB_DEFAULT_BRANCH=$REPLY_VALUE
    DEFAULT_BRANCH=$NESTI_GITLAB_DEFAULT_BRANCH
    REPO_PATH=$NESTI_GITLAB_REPOSITORY
    PROJECT_URL="$NESTI_GITLAB_URL/$NESTI_GITLAB_REPOSITORY"
fi
# Forge host without scheme, path or port: the fallback commit e-mail domain.
FORGE_HOST=${PROJECT_URL#*://}
FORGE_HOST=${FORGE_HOST%%/*}
FORGE_HOST=${FORGE_HOST%%:*}
ask NESTI_ISSUE_LABEL "Opt-in issue label" valid_nonempty
NESTI_ISSUE_LABEL=$REPLY_VALUE

PROJECT_NAME=${REPO_PATH##*/}
if [ -z "${NESTI_PROJECT_PATH-}" ]; then
    # The saved path only stays the default while it still names this project.
    current_path=$(file_get NESTI_PROJECT_PATH "$ENV_FILE")
    if [ -n "$current_path" ]; then current_path=$(local_project_path "$current_path"); fi
    if [ -n "$current_path" ] && [ "$(basename "$current_path")" = "$PROJECT_NAME" ]; then
        NESTI_PROJECT_PATH=$current_path
    else
        NESTI_PROJECT_PATH="$(dirname "$PWD")/$PROJECT_NAME"
    fi
fi
NESTI_PROJECT_PATH=$(local_project_path "$NESTI_PROJECT_PATH")
ask NESTI_PROJECT_PATH "Local checkout of the project" valid_path
PROJECT_CHECKOUT=$(local_project_path "$REPLY_VALUE")
NESTI_PROJECT_PATH=$PROJECT_CHECKOUT
if [ "$WINDOWS" -eq 1 ]; then
    project_drive=${PROJECT_CHECKOUT:0:1}
    NESTI_PROJECT_PATH="/run/desktop/mnt/host/${project_drive,,}${PROJECT_CHECKOUT:2}"
fi
export NESTI_PROJECT_PATH

# Providers: y/N each. Order and active/inactive are changed later in the nesti menu.
PRIORITY_NOW=$(default_for NESTI_PROVIDER_PRIORITY | tr -d '[:space:]')
SELECTED="" SELECTED_CONSUMERS=""
for name in claude chatgpt antigravity; do
    def=n
    case ",$PRIORITY_NOW," in *",$name,"*) def=y ;; esac
    if yes_no "Use your $name subscription (consumer; login follows once the containers run)?" "$def"; then
        SELECTED="$SELECTED $name" SELECTED_CONSUMERS="$SELECTED_CONSUMERS $name"
    fi
done

env_set NESTI_FORGE "$NESTI_FORGE"
if [ "$NESTI_FORGE" = github ]; then
    env_set NESTI_GITHUB_URL "$NESTI_GITHUB_URL"
    env_set NESTI_GITHUB_API_URL "$NESTI_GITHUB_API_URL"
    env_set NESTI_GITHUB_TOKEN "$NESTI_GITHUB_TOKEN"
    env_set NESTI_GITHUB_REPOSITORY "$NESTI_GITHUB_REPOSITORY"
    env_set NESTI_GITHUB_DEFAULT_BRANCH "$NESTI_GITHUB_DEFAULT_BRANCH"
else
    env_set NESTI_GITLAB_URL "$NESTI_GITLAB_URL"
    env_set NESTI_GITLAB_TOKEN "$NESTI_GITLAB_TOKEN"
    env_set NESTI_GITLAB_REPOSITORY "$NESTI_GITLAB_REPOSITORY"
    env_set NESTI_GITLAB_DEFAULT_BRANCH "$NESTI_GITLAB_DEFAULT_BRANCH"
    GITLAB_HOST=$("${PYTHON[@]}" -c 'import sys, urllib.parse; print(urllib.parse.urlsplit(sys.argv[1]).hostname, end="")' "$NESTI_GITLAB_URL")
    NESTI_GITLAB_REPO_HTTPS="$NESTI_GITLAB_URL/$NESTI_GITLAB_REPOSITORY.git"
    NESTI_GITLAB_REPO_SSH="git@$GITLAB_HOST:$NESTI_GITLAB_REPOSITORY.git"
    env_set NESTI_GITLAB_REPO_HTTPS "$NESTI_GITLAB_REPO_HTTPS"
    env_set NESTI_GITLAB_REPO_SSH "$NESTI_GITLAB_REPO_SSH"
fi
env_set NESTI_PROJECT_PATH "$NESTI_PROJECT_PATH"
env_set NESTI_ISSUE_LABEL "$NESTI_ISSUE_LABEL"

for api in OPENROUTER ANTHROPIC CLOUDFLARE GROQ ZAI OPENAI; do
    case $api in
        OPENROUTER) name=openrouter secret="openrouter API key" ;;
        ANTHROPIC) name=anthropic secret="anthropic API key" ;;
        CLOUDFLARE) name=cloudflare secret="Cloudflare API token (Workers AI Read permission)" ;;
        GROQ) name=groq secret="groq API key" ;;
        ZAI) name=zai secret="Z.ai Standard API key (not a Coding Plan key)" ;;
        OPENAI) name=openai secret="OpenAI API key (not a ChatGPT subscription)" ;;
    esac
    def=n
    [ "$(default_for "${api}_API_ENABLED")" = true ] && def=y
    if yes_no "Use the $name Platform API (billed per token)?" "$def"; then
        ask_secret "${api}_API_KEY" "$secret" required
        env_set "${api}_API_KEY" "$REPLY_VALUE"
        if [ "$api" = OPENROUTER ]; then
            ask OPENROUTER_MODEL "OpenRouter model" valid_nonempty
            env_set OPENROUTER_MODEL "$REPLY_VALUE"
        elif [ "$api" = CLOUDFLARE ]; then
            ask CLOUDFLARE_ACCOUNT_ID "Cloudflare account ID" valid_nonempty
            env_set CLOUDFLARE_ACCOUNT_ID "$REPLY_VALUE"
            ask CLOUDFLARE_MODEL "Cloudflare model (author/model or @cf/author/model)" valid_nonempty
            env_set CLOUDFLARE_MODEL "$REPLY_VALUE"
        elif [ "$api" = GROQ ]; then
            ask GROQ_MODEL "Groq model" valid_nonempty
            env_set GROQ_MODEL "$REPLY_VALUE"
        elif [ "$api" = ZAI ]; then
            ask ZAI_MODEL "Z.ai model" valid_nonempty
            env_set ZAI_MODEL "$REPLY_VALUE"
        elif [ "$api" = OPENAI ]; then
            ask OPENAI_MODEL "OpenAI model" valid_nonempty
            env_set OPENAI_MODEL "$REPLY_VALUE"
        fi
        env_set "${api}_API_ENABLED" true
        SELECTED="$SELECTED $name"
    else
        env_set "${api}_API_ENABLED" false
    fi
done
# Kept: current entries still chosen (deepseek is not asked), then new picks in question order.
NESTI_PROVIDER_PRIORITY=""
for name in $(printf '%s' "$PRIORITY_NOW" | tr ',' ' ') $SELECTED; do
    case " deepseek $SELECTED " in *" $name "*) ;; *) continue ;; esac
    case ",$NESTI_PROVIDER_PRIORITY," in *",$name,"*) continue ;; esac
    NESTI_PROVIDER_PRIORITY="${NESTI_PROVIDER_PRIORITY:+$NESTI_PROVIDER_PRIORITY,}$name"
done
env_set NESTI_PROVIDER_PRIORITY "$NESTI_PROVIDER_PRIORITY"

if [ "$INTERACTIVE" -eq 1 ]; then
    cat <<'EOF'
Telegram alerts (optional). With a bot token and a chat id, Nesti posts run alerts to that
chat: an LLM provider failed or the coder was escalated, a subscription's quota is low, or an
issue failed (planning, tests, push). Nesti only sends; it never reads the chat.
Leave both empty to turn alerts off. Token: create a bot with @BotFather.
Chat id: add the bot to your chat, then ask @userinfobot.
EOF
fi
ask_secret TELEGRAM_BOT_TOKEN "Telegram bot token (for run alerts; Enter skips)"
env_set TELEGRAM_BOT_TOKEN "$REPLY_VALUE"
ask TELEGRAM_CHAT_ID "Telegram chat id (where the alerts go; Enter skips)"
env_set TELEGRAM_CHAT_ID "$REPLY_VALUE"

# --- 4. Forge check ------------------------------------------------------------
# github_check probe|labels: probe verifies push permission and issues, prints the token owner's login;
# labels creates the three intake labels when missing.
github_check() {
    NESTI_GH_TOKEN=$NESTI_GITHUB_TOKEN NESTI_GH_API=$NESTI_GITHUB_API_URL NESTI_GH_REPO=$NESTI_GITHUB_REPOSITORY \
    NESTI_GH_LABEL=$NESTI_ISSUE_LABEL "${PYTHON[@]}" - "$1" <<'PY'
import json, os, ssl, sys, urllib.error, urllib.parse, urllib.request

base = os.environ["NESTI_GH_API"]
repo = os.environ["NESTI_GH_REPO"]
label = os.environ["NESTI_GH_LABEL"]
context = None
if sys.platform == "darwin" and os.path.isfile("/etc/ssl/cert.pem"):
    # python.org's macOS Python has no CA certificates until "Install Certificates.command" runs: add Apple's.
    context = ssl.create_default_context()
    context.load_verify_locations("/etc/ssl/cert.pem")

def call(method, path, body=None, missing_ok=False):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": "Bearer " + os.environ["NESTI_GH_TOKEN"], "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        sys.exit(f"  {method} {path}: HTTP {exc.code} {exc.read().decode(errors='replace')[:300]}")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"  {method} {path}: {exc}")

if sys.argv[1] == "probe":
    info = call("GET", f"/repos/{repo}")
    if not (info.get("permissions") or {}).get("push"):
        sys.exit(f"  no push permission on {info['full_name']}; the token needs Contents read and write")
    if not info.get("has_issues"):
        sys.exit("  issues are disabled on this repository")
    login = call("GET", "/user")["login"]
    print(f"GitHub: {info['html_url']} (push permission, token owner '{login}')", file=sys.stderr)
    print(login, end="")
else:
    for name in (label, f"{label}::in-progress", f"{label}::pause"):
        if call("GET", f"/repos/{repo}/labels/{urllib.parse.quote(name, safe='')}", missing_ok=True):
            print(f"  Label '{name}' exists.")
        else:
            call("POST", f"/repos/{repo}/labels", {"name": name, "color": "1f75cb"})
            print(f"  Label '{name}' created.")
PY
}

if [ "$NESTI_FORGE" = github ]; then
    STEP="GitHub check"
    GH_LOGIN=$(github_check probe) || die "GitHub check failed."
    TOKEN_LOGIN=$GH_LOGIN
    # A personal token makes the maintainer's own replies look like Nesti's notes (domain answers never resolve).
    if [ "$INTERACTIVE" -eq 1 ]; then
        yes_no "Is '$GH_LOGIN' a dedicated bot account for Nesti?" n \
            || die "use a dedicated bot account's token: with a personal token your own replies count as Nesti's notes."
    else
        echo "Warning: '$GH_LOGIN' must be a dedicated bot account; with a personal token your own replies count as Nesti's notes." >&2
    fi
    github_check labels || die "GitHub check failed."
else
    STEP="GitLab check"
    GL_LOGIN=$(NESTI_GL_TOKEN=$NESTI_GITLAB_TOKEN NESTI_GL_URL=$NESTI_GITLAB_URL NESTI_GL_PROJECT=$NESTI_GITLAB_REPOSITORY \
    NESTI_GL_LABEL=$NESTI_ISSUE_LABEL NESTI_GL_VERIFY=$(default_for NESTI_GITLAB_SSL_VERIFY) \
    "${PYTHON[@]}" - <<'PY'
import json, os, ssl, sys, urllib.error, urllib.parse, urllib.request

base = os.environ["NESTI_GL_URL"] + "/api/v4"
project = urllib.parse.quote(os.environ["NESTI_GL_PROJECT"], safe="")
label = os.environ["NESTI_GL_LABEL"]
if os.environ["NESTI_GL_VERIFY"].lower() == "false":
    context = ssl._create_unverified_context()
elif sys.platform == "darwin" and os.path.isfile("/etc/ssl/cert.pem"):
    # python.org's macOS Python has no CA certificates until "Install Certificates.command" runs: add Apple's.
    context = ssl.create_default_context()
    context.load_verify_locations("/etc/ssl/cert.pem")
else:
    context = None

def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers={
        "PRIVATE-TOKEN": os.environ["NESTI_GL_TOKEN"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        sys.exit(f"  {method} {path}: HTTP {exc.code} {exc.read().decode(errors='replace')[:300]}")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"  {method} {path}: {exc}")

info = call("GET", f"/projects/{project}")
permissions = info.get("permissions") or {}
level = max((permissions.get(k) or {}).get("access_level", 0) for k in ("project_access", "group_access"))
if level < 30:
    sys.exit(f"  access level {level} on {info['path_with_namespace']}; Developer (30) or higher is required")
if not info.get("issues_enabled"):
    sys.exit("  issues are disabled on this project")
login = call("GET", "/user")["username"]
print(f"GitLab: {info['web_url']} (access level {level}, token owner '{login}')", file=sys.stderr)
labels = call("GET", f"/projects/{project}/labels?search={urllib.parse.quote(label)}&per_page=100")
if any(item["name"] == label for item in labels):
    print(f"  Label '{label}' exists.", file=sys.stderr)
else:
    call("POST", f"/projects/{project}/labels", {"name": label, "color": "#1f75cb"})
    print(f"  Label '{label}' created.", file=sys.stderr)
print(login, end="")
PY
    ) || die "GitLab check failed."
    TOKEN_LOGIN=$GL_LOGIN
    # A personal token makes the maintainer's own replies look like Nesti's notes (domain answers never resolve).
    if [ "$INTERACTIVE" -eq 1 ]; then
        yes_no "Is '$GL_LOGIN' a dedicated bot account for Nesti?" n \
            || die "use a dedicated bot account's token: with a personal token your own replies count as Nesti's notes."
    else
        echo "Warning: '$GL_LOGIN' must be a dedicated bot account; with a personal token your own replies count as Nesti's notes." >&2
    fi
fi

# --- 5. Project checkout ---------------------------------------------------------
STEP="project checkout"
# The token header reaches git through its environment, scoped to the forge URL: never argv (ps) or .git/config.
git_https() {  # <forge url> <user:token> <git args...>
    local major minor
    IFS=. read -r major minor _ <<<"$(git --version | awk '{print $3}')"
    if ! (( major > 2 || (major == 2 && minor >= 31) )); then
        echo "install.sh: git >= 2.31 is required for token-less HTTPS git (found $(git --version)); use SSH or upgrade git" >&2
        return 1
    fi
    # No base64 -w0: macOS's BSD base64 has no -w; tr drops GNU's line wrapping.
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.$1/.extraHeader" \
        GIT_CONFIG_VALUE_0="Authorization: Basic $(printf '%s' "$2" | base64 | tr -d '\n')" \
        git "${@:3}"
}
# project_git <git args...>: git with the forge token over HTTPS, or the user's own SSH key.
project_git() {
    if [ -n "$GIT_FORGE_URL" ]; then git_https "$GIT_FORGE_URL" "$GIT_CREDENTIAL" "$@"; else git "$@"; fi
}
# checkout_empty DIR: nothing besides .git and a README.md file.
checkout_empty() (
    shopt -s dotglob nullglob
    for entry in "$1"/*; do
        case ${entry##*/} in
            .git) ;;
            README.md) [ -f "$entry" ] && [ ! -L "$entry" ] || return 1 ;;
            *) return 1 ;;
        esac
    done
)
# detect_backend DIR: sets NESTI_BACKEND and BACKEND_DIR from the first Laravel app in DIR or a folder of it;
# status 1, NESTI_BACKEND untouched, when there is none.
detect_backend() {
    for BACKEND_DIR in "$1" "$1"/*/; do
        BACKEND_DIR=${BACKEND_DIR%/}
        if [ -f "$BACKEND_DIR/artisan" ]; then NESTI_BACKEND=php; return 0; fi
        if grep -qs '^laravel-rust[[:space:]]*=' "$BACKEND_DIR/Cargo.toml"; then NESTI_BACKEND=rust; return 0; fi
    done
    return 1
}
SCAFFOLD_MESSAGE="feat: initial Nesti orchestrator setup"
# scaffold_commit BRANCH LOGIN HOST: commits the scaffold (an unborn HEAD becomes BRANCH). A missing user.name,
# or a missing user.email and EMAIL, is filled with the token owner LOGIN, per command and never saved: git
# would otherwise guess it from the account and host name. GIT_*/author.*/committer.* settings still win.
scaffold_commit() {
    local identity=()
    if ! git -C "$PROJECT_CHECKOUT" rev-parse -q --verify HEAD >/dev/null; then
        git -C "$PROJECT_CHECKOUT" symbolic-ref HEAD "refs/heads/$1" || return
    fi
    # `|| :`: an unset key exits 1, which would fire the ERR trap inside the command substitution (bash 3.2).
    [ -n "$(git -C "$PROJECT_CHECKOUT" config --get user.name || :)" ] || identity=(-c "user.name=$2")
    if [ -z "${EMAIL-}" ] && [ -z "$(git -C "$PROJECT_CHECKOUT" config --get user.email || :)" ]; then
        identity+=(-c "user.email=$2@users.noreply.$3")
    fi
    git -C "$PROJECT_CHECKOUT" add -A || return
    git ${identity[@]+"${identity[@]}"} -C "$PROJECT_CHECKOUT" commit -q -m "$SCAFFOLD_MESSAGE"
}
# scaffold_push BRANCH: HEAD to BRANCH of the configured repository (created on an empty remote);
# a failure only warns with the manual command, the commit stays.
scaffold_push() {
    project_git -C "$PROJECT_CHECKOUT" push "$GIT_REMOTE" "HEAD:refs/heads/$1" && return 0
    echo "Warning: pushing the initial commit failed; push it with: git -C \"$PROJECT_CHECKOUT\" push $GIT_REMOTE HEAD:refs/heads/$1" >&2
}
if [ "$NESTI_FORGE" = github ]; then
    GIT_REMOTE="$NESTI_GITHUB_URL/$NESTI_GITHUB_REPOSITORY.git" GIT_FORGE_URL=$NESTI_GITHUB_URL
    GIT_CREDENTIAL="x-access-token:$NESTI_GITHUB_TOKEN"
elif [ "$(default_for NESTI_GITLAB_USE_SSH)" = true ]; then
    GIT_REMOTE=$NESTI_GITLAB_REPO_SSH GIT_FORGE_URL="" GIT_CREDENTIAL=""
else
    GIT_REMOTE=$NESTI_GITLAB_REPO_HTTPS GIT_FORGE_URL=$NESTI_GITLAB_URL GIT_CREDENTIAL="oauth2:$NESTI_GITLAB_TOKEN"
fi
# An existing folder without any entry is cloned into.
if [ -e "$PROJECT_CHECKOUT" ] && [ -n "$(ls -A "$PROJECT_CHECKOUT")" ]; then
    [ -d "$PROJECT_CHECKOUT" ] && [ ! -L "$PROJECT_CHECKOUT" ] \
        || die "$PROJECT_CHECKOUT must be a directory, not a symlink."
    echo "Project checkout: $PROJECT_CHECKOUT (existing)"
else
    project_git clone "$GIT_REMOTE" "$PROJECT_CHECKOUT"
    echo "Project checkout: $PROJECT_CHECKOUT (cloned)"
fi
# Empty (nothing but README.md): scaffolded and committed below, before the orchestrator polls.
SCAFFOLD=0
if checkout_empty "$PROJECT_CHECKOUT"; then
    [ -e "$PROJECT_CHECKOUT/.git" ] \
        || die "$PROJECT_CHECKOUT holds only README.md and is not a Git checkout of $REPO_PATH: remove it and re-run ./install.sh to clone it."
    SCAFFOLD=1
fi

# Backend and app mode: asked after the checkout, so an existing app decides its backend and an
# empty repository's scaffold follows the same answers.
STEP="backend"
if [ "$SCAFFOLD" -eq 1 ]; then echo "The repository looks empty; Nesti will scaffold it."; fi
BACKEND_FOUND=""
if detect_backend "$PROJECT_CHECKOUT"; then
    BACKEND_FOUND=" (found in $BACKEND_DIR)"
else
    if [ "$INTERACTIVE" -eq 1 ]; then
        cat <<'EOF'
Which Laravel backend should Nesti develop?
  1) Laravel 13 (PHP)
  2) Laravel for Rust 0.7 (beta: releases before 1.0 may break APIs; no OpenAPI checks)
EOF
    fi
    ask NESTI_BACKEND "Choose 1 or 2" valid_backend
    NESTI_BACKEND=$(backend_value "$REPLY_VALUE")
fi
BACKEND_NAME="Laravel PHP" POSTGRES_IMAGE=postgres:15
if [ "$NESTI_BACKEND" = rust ]; then BACKEND_NAME="Laravel for Rust" POSTGRES_IMAGE=postgres:18-alpine; fi
[ -z "$BACKEND_FOUND" ] || echo "Backend: $BACKEND_NAME$BACKEND_FOUND"
env_set NESTI_BACKEND "$NESTI_BACKEND"
STEP="app mode"
if [ "$INTERACTIVE" -eq 1 ]; then
    cat <<'EOF'
What will you use Nesti for?
  1) Laravel API only (backend)
  2) Laravel API (backend) + SPA (frontend)
Nesti does not build Laravel apps that render their own frontend (Blade, Inertia, Livewire).
EOF
fi
ask NESTI_APP_MODE "Choose 1 or 2" valid_app_mode
NESTI_APP_MODE=$(app_mode_value "$REPLY_VALUE")
if [ "$NESTI_APP_MODE" = spa ]; then
    if [ "$INTERACTIVE" -eq 1 ]; then
        cat <<'EOF'
Which frontend should Nesti build?
  1) PrimeVue 5 (Vue 3)
  2) React 19 + Mantine 9 (MIT)
Licence note: PrimeVue 5 is distributed under the PrimeUI License, not MIT. The free Community
licence covers only eligible organisations (https://primeui.dev/licenses/community); others need
a commercial licence and a PrimeUI licence key. Projects Nesti builds with option 1 inherit that.
EOF
    fi
    ask NESTI_FRONTEND "Choose 1 or 2" valid_frontend
    NESTI_FRONTEND=$(frontend_value "$REPLY_VALUE")
fi
env_set NESTI_APP_MODE "$NESTI_APP_MODE"
if [ "$NESTI_APP_MODE" = spa ]; then env_set NESTI_FRONTEND "$NESTI_FRONTEND"; fi
# Laravel variant of the scaffold (PHP only): --yes and non-TTY runs take the default blank project.
SCAFFOLD_ARGS=()
if [ "$SCAFFOLD" -eq 1 ] && [ "$INTERACTIVE" -eq 1 ] && [ "$NESTI_BACKEND" = php ]; then
    cat <<'EOF'
Which Laravel project should Nesti scaffold?
  1) Laravel - default blank project
  2) Laravel - domain focused blank project
EOF
    while :; do
        read -r -p "Choose 1 or 2 [1]: " variant || variant=""
        case ${variant:-1} in
            1) break ;;
            2) SCAFFOLD_ARGS=(--domain-focused); break ;;
            *) echo "  choose 1 or 2" >&2 ;;
        esac
    done
fi

# --- 6. Containers -------------------------------------------------------------
STEP="containers"
mkdir -p state logs
# Generic plugin storage and the external event network only; plugins are installed with `nesti /plugin`.
mkdir -p .private/plugins/packages .private/plugins/work .private/plugins/config .private/plugins/secrets \
    .private/plugins/tmp state/plugins/runtime
chmod 700 .private/plugins/config .private/plugins/secrets
docker network inspect nesti-plugins >/dev/null 2>&1 || docker network create --internal nesti-plugins >/dev/null
docker image inspect "$POSTGRES_IMAGE" >/dev/null 2>&1 || docker pull "$POSTGRES_IMAGE"
# Stats and orchestrator share an image tag; concurrent exports race on a clean install.
COMPOSE_PARALLEL_LIMIT=1 "${COMPOSE[@]}" build
# Behind a Compose profile: a PHP installation never builds this multi-GB image.
if [ "$NESTI_BACKEND" = rust ]; then "${COMPOSE[@]}" --profile rust build nesti-sandbox-rust; fi
if [ "$WINDOWS" -eq 1 ]; then
    docker run --rm --name "nesti-install-check-$$" --network none \
        --mount "type=bind,source=$NESTI_PROJECT_PATH,target=$NESTI_PROJECT_PATH,readonly" \
        --entrypoint python nesti-orchestrator:latest \
        -c 'import os, sys; assert os.path.isdir(sys.argv[1]), sys.argv[1]' "$NESTI_PROJECT_PATH" \
        || die "project mount failed: use Docker Desktop's WSL 2 Linux engine and a shared local drive."
fi
if [ "$SCAFFOLD" -eq 1 ]; then
    STEP="project scaffold"
    # A running older orchestrator would poll the half-scaffolded checkout; up -d below starts it again.
    "${COMPOSE[@]}" stop nesti-orchestrator
    # One-shot run of the orchestrator image (no Redis/Qdrant, no polling) with the pipeline's own scaffold tools.
    "${COMPOSE[@]}" run --rm --no-deps -T --entrypoint python nesti-orchestrator -m scripts.scaffold_project \
        ${SCAFFOLD_ARGS[@]+"${SCAFFOLD_ARGS[@]}"} \
        || die "scaffolding $PROJECT_CHECKOUT failed (output above); re-run ./install.sh to retry."
    scaffold_commit "$DEFAULT_BRANCH" "$TOKEN_LOGIN" "$FORGE_HOST" \
        || die "committing the scaffold failed (output above); commit and push it yourself: git -C \"$PROJECT_CHECKOUT\" add -A && git -C \"$PROJECT_CHECKOUT\" commit -m '$SCAFFOLD_MESSAGE' && git -C \"$PROJECT_CHECKOUT\" push $GIT_REMOTE HEAD:refs/heads/$DEFAULT_BRANCH"
    scaffold_push "$DEFAULT_BRANCH"
    STEP="containers"
fi
"${COMPOSE[@]}" up -d

# --- 7. Readiness --------------------------------------------------------------
STEP="readiness"
PROVIDERS=""
for _ in $(seq 1 60); do
    if PROVIDERS=$(docker exec nesti-orchestrator nesti /provider 2>/dev/null); then break; fi
    PROVIDERS=""
    sleep 2
done
if [ -z "$PROVIDERS" ]; then
    "${COMPOSE[@]}" logs --tail 50 nesti-orchestrator >&2 || true
    die "nesti-orchestrator did not answer 'nesti /provider' within 120 s."
fi

# --- 8. Providers --------------------------------------------------------------
STEP="providers"
authenticated() { grep -qE "^[[:space:]]*- $1 \(Authenticated\)" <<<"$PROVIDERS"; }
for name in $SELECTED_CONSUMERS; do
    authenticated "$name" && continue
    if [ "$INTERACTIVE" -eq 1 ]; then
        docker exec -it nesti-orchestrator nesti /provider login "$name" \
            || echo "  Login for $name did not finish; retry with: nesti /provider login $name"
    else
        echo "Log in later: docker exec -it nesti-orchestrator nesti /provider login $name"
    fi
done
PROVIDERS=$(docker exec nesti-orchestrator nesti /provider 2>/dev/null || true)
AUTHED=""
for name in $SELECTED_CONSUMERS; do
    if authenticated "$name"; then AUTHED="${AUTHED:+$AUTHED, }$name"; fi
done
if [ -z "$AUTHED" ] && ! grep -qE '^(DEEPSEEK|ANTHROPIC|OPENROUTER|CLOUDFLARE|GROQ|ZAI|OPENAI)_API_ENABLED=true$' "$ENV_FILE"; then
    echo "Warning: no consumer subscription is logged in and no Platform API is enabled; Nesti cannot call an LLM." >&2
fi

# --- 9. Launcher ---------------------------------------------------------------
STEP="launcher"
# Optional host menu; failures preserve both an existing venv and the plain CLI.
install_menu() {
    local venv_py
    if [ ! -e .venv ] && [ ! -L .venv ]; then
        "${PYTHON[@]}" -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
            || { echo "  host Python is older than 3.9" >&2; return 1; }
        "${PYTHON[@]}" -m venv .venv \
            || { rm -rf .venv; echo "  python -m venv failed (Debian/Ubuntu: install python3-venv)" >&2; return 1; }
    fi
    venv_py=.venv/bin/python
    [ -x .venv/Scripts/python.exe ] && venv_py=.venv/Scripts/python.exe
    "$venv_py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
        || { echo "  .venv Python is older than 3.9 or unavailable" >&2; return 1; }
    "$venv_py" -m pip install --disable-pip-version-check -q -r requirements-host.txt
}
# Windows: append DIR to the persistent User Path (HKCU\Environment value NAME, default Path)
# unless already listed. Keeps the value's kind and %VAR% references (setx would truncate it
# at 1024 chars), then broadcasts WM_SETTINGCHANGE. Prints added|present; non-zero on failure.
windows_user_path_add() {
    local dir ps out
    dir=$(cygpath -w -- "$1") || return 1
    ps=$(cat <<'PS'
$ErrorActionPreference = 'Stop'
$dir = $env:NESTI_PATH_DIR.TrimEnd('\')
$name = $env:NESTI_PATH_NAME
$state = 'present'
$key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
try {
    $old = [string]$key.GetValue($name, '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
    if ($key.GetValueNames() -contains $name) { $kind = $key.GetValueKind($name) }
    $found = $false
    foreach ($entry in $old -split ';') {
        $entry = [Environment]::ExpandEnvironmentVariables($entry.Trim().Trim('"'))
        $entry = ($entry -replace '^/([A-Za-z])/', '$1:/').Replace('/', '\').TrimEnd('\')
        if ($entry -ieq $dir) { $found = $true }
    }
    if (-not $found) {
        if ($old -eq '' -or $old.EndsWith(';')) { $new = $old + $dir } else { $new = $old + ';' + $dir }
        $key.SetValue($name, $new, $kind)
        $state = 'added'
    }
} finally { $key.Close() }
if ($state -eq 'added') {
    $sig = '[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint msg, UIntPtr wParam, string lParam, uint flags, uint timeout, out UIntPtr result);'
    Add-Type -Namespace NestiInstall -Name Win32 -MemberDefinition $sig
    $result = [UIntPtr]::Zero
    [void][NestiInstall.Win32]::SendMessageTimeout([IntPtr]0xffff, 0x1A, [UIntPtr]::Zero, 'Environment', 2, 5000, [ref]$result)
}
$state
PS
)
    out=$(NESTI_PATH_DIR="$dir" NESTI_PATH_NAME="${2:-Path}" powershell.exe -NoProfile -NonInteractive -Command "$ps") || return 1
    printf '%s\n' "${out%$'\r'}"
}
if ! install_menu; then
    echo "Warning: the interactive 'nesti' menu is not installed; every 'nesti <command>' still works. Re-run ./install.sh to retry." >&2
fi
LAUNCHER="$HOME/.local/bin/nesti"
TARGET=$(readlink -f scripts/nesti)
if [ "$WINDOWS" -eq 1 ] || [ "$(readlink -f "$LAUNCHER" 2>/dev/null || true)" != "$TARGET" ]; then
    if yes_no "Install $LAUNCHER for scripts/nesti?" y; then
        mkdir -p "$HOME/.local/bin"
        if [ "$WINDOWS" -eq 1 ]; then
            # Git Bash ln may copy instead of linking; scripts/nesti sets its own Docker argument guard.
            rm -f "$LAUNCHER"
            printf '#!/usr/bin/env bash\nexec %q "$@"\n' "$TARGET" > "$LAUNCHER"
            chmod +x "$LAUNCHER"
            "$LAUNCHER" /provider >/dev/null || die "installed launcher could not reach the provider CLI."
        else
            ln -sf "$TARGET" "$LAUNCHER"
        fi
        echo "Installed $LAUNCHER."
    fi
fi
if [ "$WINDOWS" -eq 1 ]; then
    # Put the launcher dir on the User Path for new terminals and on this process's PATH.
    if [ -e "$LAUNCHER" ]; then
        win_bin=$(cygpath -w -- "$HOME/.local/bin")
        if path_state=$(windows_user_path_add "$HOME/.local/bin"); then
            case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) PATH="$HOME/.local/bin:$PATH" ;; esac
            [ "$path_state" != added ] || echo "Added $win_bin to your Windows user Path; open a new terminal to use 'nesti'."
        else
            echo "Warning: could not add $win_bin to your Windows user Path; add it under Settings > System > About > Advanced system settings > Environment Variables, then open a new terminal to use 'nesti'." >&2
        fi
    fi
else
    PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
    case ":$PATH:" in
        *":$HOME/.local/bin:"*) ;;
        *) if [ "$SYSTEM" = Darwin ] && [ -e "$LAUNCHER" ] && [[ "${SHELL-}" == */zsh ]] \
                && yes_no "Add ~/.local/bin to your PATH in ~/.zprofile?" y; then
               grep -qxF "$PATH_LINE" "$HOME/.zprofile" 2>/dev/null || printf '\n%s\n' "$PATH_LINE" >> "$HOME/.zprofile"
               echo "Added ~/.local/bin to your PATH in ~/.zprofile; open a new terminal to use 'nesti'."
           elif [ "$SYSTEM" = Darwin ]; then
               echo "Warning: $HOME/.local/bin is not on PATH; add this line to your shell profile to use 'nesti': $PATH_LINE" >&2
           else
               echo "Warning: $HOME/.local/bin is not on PATH; add it to use 'nesti'." >&2
           fi ;;
    esac
fi

# --- 10. Preflight -------------------------------------------------------------
STEP="preflight"
if [ "$YES" -eq 0 ] && yes_no "Run the preflight check? It creates and closes a probe issue on $FORGE_NAME." n; then
    docker exec nesti-orchestrator python scripts/preflight.py
fi

# --- 11. Summary ---------------------------------------------------------------
STEP="summary"
cat <<EOF

Nesti is installed.
  Project:   $PROJECT_URL
  Checkout:  $PROJECT_CHECKOUT
  Mount:     $NESTI_PROJECT_PATH
  Backend:   $BACKEND_NAME
  Label:     $NESTI_ISSUE_LABEL
  Providers: ${AUTHED:-none authenticated}

Next steps:
  - interactive menu: nesti
  - provider order, active/inactive: nesti (menu: Provider priority) or nesti /provider priority
  - open an issue on the project with the '$NESTI_ISSUE_LABEL' label
  - follow the run: ${COMPOSE[*]} logs -f nesti-orchestrator
  - usage statistics: nesti /stats
  - architecture view: nesti /arch
EOF
if [ -z "$SELECTED" ]; then
    cat <<'EOF'

Note:
  - To let Nesti perform its initial, project-specific configuration, log in to one of your subscriptions or enter an API key.
EOF
fi
