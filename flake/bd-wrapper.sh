# The launcher owns attribution. A queued job is more specific than the
# session that submitted it. Managed owners keep their claim name across
# sessions. Standalone services declare their actor in the unit.
set -euo pipefail
# Piped notes and here-documents leave only stderr on the terminal.
interactive=false
if [[ -t 0 || -t 2 ]]; then interactive=true; fi
actor=""
if [[ -n ${AGENTCTL_JOB_ID:-} ]]; then
  actor="agentctl:$AGENTCTL_JOB_ID"
elif [[ -n ${SINNIX_OWNER:-} ]]; then
  actor="owner-$SINNIX_OWNER"
elif [[ -n ${CLAUDE_CODE_SESSION_ID:-} ]]; then
  actor="claude:$CLAUDE_CODE_SESSION_ID"
elif [[ -n ${CODEX_THREAD_ID:-} ]]; then
  actor="codex:$CODEX_THREAD_ID"
elif [[ -n ${SINNIX_AGENT_SCOPE:-} ]]; then
  actor="scope:$SINNIX_AGENT_SCOPE"
elif [[ -n ${BEADS_ACTOR:-} && ($interactive == true || $(</proc/self/cgroup) == */"$BEADS_ACTOR.service") ]]; then
  actor=$BEADS_ACTOR
fi
unset BEADS_ACTOR

# Resolve the directory before bd follows a store redirect. Leave arguments
# after -- alone, including anything that looks like a global option.
args=()
directory=""
while (($#)); do
  case "$1" in
  --) break ;;
  --directory | -C)
    directory=${2:?bd needs a directory}
    shift
    ;;
  --directory=)
    echo "bd needs a directory" >&2; exit 64
    ;;
  --directory=*) directory=${1#--directory=} ;;
  -C?*) directory=${1#-C} ;;
  --actor | --actor=*)
    if [[ $1 == --actor ]]; then
      named=${2:?bd needs an actor}
      shift
    else
      named=${1#--actor=}
    fi
    if [[ -z $named || (-n $actor && $actor != "$named") || (-z $actor && $interactive == false) ]]; then
      echo "bd: actor must match the launch identity" >&2
      exit 64
    fi
    actor=$named
    ;;
  --readonly=*)
    if [[ -z $actor && $interactive == false && $1 != --readonly=true ]]; then
      echo "bd: noninteractive writes need a launch identity" >&2
      exit 64
    fi
    args+=("$1")
    ;;
  *) args+=("$1") ;;
  esac
  shift
done
if [[ -n $directory ]]; then
  cd -- "$directory"
fi
if [[ -n $actor ]]; then
  export BEADS_ACTOR="$actor"
elif $interactive; then
  export BEADS_ACTOR="operator:$UID"
else
  # Let bd classify writes, including claim flags on otherwise read-only verbs.
  args=(--readonly "${args[@]}")
fi
# bd derives the optional issue owner separately from the audit actor.
# Let it see only the global email. An empty override also masks a local
# fixture email when the operator has no global identity configured.
if [[ -n ${BEADS_ACTOR:-} ]]; then
  unset GIT_AUTHOR_EMAIL
  email=$(git config --global --get user.email) || email=""
  # An inherited git -c takes precedence over GIT_CONFIG_COUNT. Append
  # the owner at that same precedence, preserving other command settings.
  override=$(git rev-parse --sq-quote "user.email=$email")
  # --sq-quote prefixes its argument with a separator. Git rejects
  # that space before the first setting.
  export GIT_CONFIG_PARAMETERS="${GIT_CONFIG_PARAMETERS:+$GIT_CONFIG_PARAMETERS }${override# }"
fi
exec "$BD_UPSTREAM" "${args[@]}" "$@"
