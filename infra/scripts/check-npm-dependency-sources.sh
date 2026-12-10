#!/usr/bin/env bash
# Checks, in a sandbox image, that npm installs a github: dependency and a tarball-URL dependency exactly when the
# environment allows them (#785).
#
#   check-npm-dependency-sources.sh refused     # run with no npm_config_allow_ variable: both must be refused
#   check-npm-dependency-sources.sh installed   # run with the ones embry0 sets for allow_git and allow_remote: all
#   check-npm-dependency-sources.sh root        # run with the one embry0 sets for allow_git: root
#
# npm 12 refuses a dependency that names a git repository (EALLOWGIT) or a tarball by URL on a host other than the
# registry's (EALLOWREMOTE) unless allow-git / allow-remote allow it. embry0 sets them in a sandbox from the
# settings document's npm section (embry0/settings/sections/npm.py), as npm_config_allow_git and
# npm_config_allow_remote. CI runs this in the QA image all three ways.
#
# The github: dependency is npm's own wrappy, pinned to a commit, so it needs github.com and codeload.github.com.
# The URL dependency is packed here and served on 127.0.0.1, which is not the registry's host. "installed" also
# runs npm ci from the lockfile npm wrote, with an empty cache: what a QA bake and a shared-volume warm run.
#
# "root" shows what root admits, offline, with git repositories made here (git+file:). A git dependency that a
# tarball dependency names is refused. A git dependency the package.json names, B, is admitted, and so is C, a git
# devDependency of B's: npm builds B (its prepare script) with a nested npm install in which B is the root project.
# C's postinstall runs, with no allowScripts approval.
set -euo pipefail

mode="${1:-}"
case "$mode" in
    refused | installed | root) ;;
    *) echo "usage: $0 refused|installed|root" >&2; exit 2 ;;
esac

GIT_DEPENDENCY="github:npm/wrappy#32493f6b9a49bdb01918f20bfa97823744246a86"
failed=0
ok() { echo "check-npm-dependency-sources: ok: $*"; }
fail() { echo "check-npm-dependency-sources: FAILED: $*" >&2; failed=1; }

work=$(mktemp -d)
server=""
cleanup() {
    if [ -n "$server" ]; then kill "$server" 2>/dev/null || true; fi
    rm -rf -- "${work:?}"
}
trap cleanup EXIT

allowed=$(env | grep -i '^npm_config_allow_' | sort | tr '\n' ' ' || true)
echo "check-npm-dependency-sources: npm $(npm --version), $mode, with: ${allowed:-no npm_config_allow_ variable}"

export npm_config_update_notifier=false npm_config_fund=false npm_config_audit=false
cache=0
# npm with a cache of its own, so no step reads what an earlier one fetched
npm_run() { cache=$((cache + 1)); npm_config_cache="$work/cache/$cache" npm "$@"; }

# The URL dependency: packed here, served on 127.0.0.1 at a port the server picks.
mkdir -p "$work/src" "$work/www"
cat > "$work/src/package.json" <<'EOF'
{"name": "url-dependency", "version": "1.0.0", "main": "index.js"}
EOF
echo 'module.exports = "url-dependency"' > "$work/src/index.js"
(cd "$work/src" && npm_run pack --silent --pack-destination "$work/www" >/dev/null)
python3 - "$work/www" "$work/port" <<'PY' &
import functools
import http.server
import os
import sys

class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=sys.argv[1]))
with open(sys.argv[2] + ".tmp", "w") as f:
    f.write(str(server.server_address[1]))
os.rename(sys.argv[2] + ".tmp", sys.argv[2])
server.serve_forever()
PY
server=$!
for _ in $(seq 100); do [ -s "$work/port" ] && break; sleep 0.1; done
[ -s "$work/port" ] || { echo "check-npm-dependency-sources: the tarball server did not start" >&2; exit 1; }
URL_DEPENDENCY="http://127.0.0.1:$(cat "$work/port")/url-dependency-1.0.0.tgz"

# project <name> <dependency json>: a directory with a package.json naming the dependencies
project() {
    mkdir -p "$work/$1"
    printf '{"name": "%s", "version": "1.0.0", "private": true, "dependencies": {%s}}\n' "$1" "$2" > "$work/$1/package.json"
    echo "$work/$1"
}
git_dep="\"wrappy\": \"$GIT_DEPENDENCY\""
url_dep="\"url-dependency\": \"$URL_DEPENDENCY\""

if [ "$mode" = refused ]; then
    for kind in git url; do
        if [ "$kind" = git ]; then dir=$(project only-git "$git_dep"); code=EALLOWGIT; else dir=$(project only-url "$url_dep"); code=EALLOWREMOTE; fi
        if out=$(cd "$dir" && npm_run install 2>&1); then
            fail "npm installed the $kind dependency, which nothing should allow here"
        elif grep -q "npm error code $code" <<<"$out"; then
            ok "the $kind dependency is refused with $code"
        else
            fail "npm failed on the $kind dependency, but not with $code:"$'\n'"$(tail -n 15 <<<"$out")"
        fi
        if [ -e "$dir/node_modules" ] && [ -n "$(ls -A "$dir/node_modules" 2>/dev/null)" ]; then
            fail "a refused install left $(ls "$dir/node_modules")"
        fi
    done
elif [ "$mode" = installed ]; then
    dir=$(project both "$git_dep, $url_dep")
    if out=$(cd "$dir" && npm_run install 2>&1); then
        ok "npm install of a github: and a tarball-URL dependency"
    else
        fail "npm install of a github: and a tarball-URL dependency failed:"$'\n'"$(tail -n 15 <<<"$out")"
    fi
    check_tree() {  # what the install left in $dir, after "$1"
        local got
        got=$(cd "$dir" && node -e '
            try { console.log(require("wrappy/package.json").version, require("url-dependency")) }
            catch (e) { console.log(e.code || e.message) }' 2>&1) || true
        if [ "$got" = "1.0.2 url-dependency" ]; then
            ok "$1: both dependencies load"
        else
            fail "$1: the installed dependencies do not load: $got"
        fi
    }
    check_tree "npm install"
    locked=$(cd "$dir" && node -e '
        const p = require("./package-lock.json").packages
        const g = p["node_modules/wrappy"] || {}, u = p["node_modules/url-dependency"] || {}
        console.log([g.resolved, u.resolved, Boolean(u.integrity)].join(" "))' 2>&1) || true
    if [[ "$locked" == *"github.com/npm/wrappy.git#32493f6b9a49bdb01918f20bfa97823744246a86 $URL_DEPENDENCY true" ]]; then
        ok "the lockfile pins the git dependency's commit and the URL dependency's integrity"
    else
        fail "the lockfile does not pin both: $locked"
    fi
    rm -rf -- "${dir:?}/node_modules"
    if out=$(cd "$dir" && npm_run ci 2>&1); then
        ok "npm ci from that lockfile, with an empty cache"
    else
        fail "npm ci from that lockfile failed:"$'\n'"$(tail -n 15 <<<"$out")"
    fi
    check_tree "npm ci"
else
    # B (named by the project) builds itself with a prepare script and names C, a git devDependency whose
    # postinstall leaves a mark; D, a tarball dependency, names C too.
    python3 - "$work" <<'PY'
import json
import os
import subprocess
import sys

work = sys.argv[1]
marks = os.path.join(work, "marks")
os.makedirs(marks)


def mark(name):
    return f"node -e \"require('fs').writeFileSync('{marks}/{name}', '')\""


def write(directory, manifest):
    os.makedirs(directory)
    with open(os.path.join(directory, "package.json"), "w") as f:
        json.dump(manifest, f)


def repo(name, manifest):
    directory = os.path.join(work, "git", name)
    write(directory, manifest)
    git = ["git", "-C", directory, "-c", "user.name=check", "-c", "user.email=check@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
    subprocess.run([*git, "add", "package.json"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", name], check=True)
    return f"git+file://{directory}#main"


c = repo("c", {"name": "c", "version": "1.0.0", "scripts": {"postinstall": mark("c-postinstall")}})
b = repo("b", {"name": "b", "version": "1.0.0", "scripts": {"prepare": mark("b-prepare")}, "devDependencies": {"c": c}})
write(os.path.join(work, "src-d"), {"name": "d", "version": "1.0.0", "dependencies": {"c": c}})
with open(os.path.join(work, "b-spec"), "w") as f:
    f.write(b)
PY
    (cd "$work/src-d" && npm_run pack --silent --pack-destination "$work/www" >/dev/null)
    dir=$(project root-tarball "\"d\": \"file:$work/www/d-1.0.0.tgz\"")
    if out=$(cd "$dir" && npm_run install 2>&1); then
        fail "npm installed C, a git dependency a tarball dependency names, under root"
    elif grep -q "npm error code EALLOWGIT" <<<"$out"; then
        ok "a git dependency that a tarball dependency names is refused with EALLOWGIT"
    else
        fail "npm failed on D, but not with EALLOWGIT:"$'\n'"$(tail -n 15 <<<"$out")"
    fi
    if [ -n "$(ls -A "$work/marks")" ]; then
        fail "the refused install ran $(ls "$work/marks" | tr '\n' ' ')"
    fi
    dir=$(project root-git "\"b\": \"$(cat "$work/b-spec")\"")
    if out=$(cd "$dir" && npm_run install 2>&1); then
        ok "npm install of B, a git dependency the package.json names"
    else
        fail "npm install of B, a git dependency the package.json names, failed:"$'\n'"$(tail -n 15 <<<"$out")"
    fi
    ran=$(ls "$work/marks" | sort | tr '\n' ' ')
    if [ "$ran" = "b-prepare c-postinstall " ]; then
        ok "root admits C, a git devDependency of B's that npm installs to build B, and C's postinstall runs: $ran"
    else
        fail "B's build should fetch C and run its postinstall; what ran: ${ran:-nothing}"
    fi
fi

if [ "$failed" -ne 0 ]; then
    echo "check-npm-dependency-sources: $mode: FAILED" >&2
    exit 1
fi
echo "check-npm-dependency-sources: $mode: all checks passed"
