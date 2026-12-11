#!/usr/bin/env bash
# Secrets live only in non-exported shell variables and an anonymous stdin pipe.
set +x
set -euo pipefail
# Unexport names even if an invoking shell previously exported the same names.
export -n token api_key backup_key selected_key REPLY
root="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd -- "$root"
compose=(docker compose --project-directory "$root" --env-file "$root/docker/launcher.env" -f "$root/compose.launch.yaml")
offline=false
check=false
no_build=false
stop=false
owns_bot=false
session_id="$$-$RANDOM-$RANDOM"
pull_network_open=false
managed_ollama=false
ollama_image='ollama/ollama:0.40.11@sha256:dea72d1e22270fe095b68fdf756d2b489d615643c5a2eaebbc5f569181e322d8'
for arg in "$@"; do
    case "$arg" in
        --offline) offline=true ;;
        --check) check=true ;;
        --no-build) no_build=true ;;
        --stop) stop=true ;;
        --help|-h)
            printf '%s\n' 'Parley: ./start.sh [--check] [--offline] [--no-build]' './stop.sh stops project bots; the database is preserved.'
            exit 0 ;;
        *) printf '%s\n' 'Unknown launcher option. Use --help.' >&2; exit 2 ;;
    esac
done

cleanup() {
    local code=$?
    trap - EXIT INT TERM
    unset token api_key backup_key || true
    if [[ -t 0 ]]; then stty echo 2>/dev/null || true; fi
    if $pull_network_open; then "${compose[@]}" --profile local-ai up -d --wait --wait-timeout 180 ollama >/dev/null 2>&1 || true; fi
    if $owns_bot; then
        actual_session="$(docker inspect --format '{{index .Config.Labels "parley.launch.session"}}' parley-bot 2>/dev/null || true)"
        if [[ "$actual_session" == "$session_id" ]]; then docker stop --time 20 parley-bot >/dev/null 2>&1 || true; fi
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
say() { printf '%s\n' "$*"; }
ask() { printf '%s' "$1" >&2; IFS= read -r REPLY || exit 130; }
secret() {
    printf '%s' "$1" >&2
    IFS= read -r -s REPLY || exit 130
    printf '\n' >&2
    [[ -n "$REPLY" && ${#REPLY} -le 4096 && "$REPLY" != *$'\r'* ]] || {
        say 'Empty/oversized secret or invalid control character.' >&2; return 2;
    }
}

find_docker() {
    until command -v docker >/dev/null 2>&1; do
        say 'Docker not found. Install Docker Desktop or Docker Engine with Compose v2.'
        ask '[1] Installation guide [2] Retry [3] Exit: '
        case "$REPLY" in
            1)
                say 'https://docs.docker.com/get-started/get-docker/'
                if [[ "$(uname -s)" == Darwin ]]; then open 'https://docs.docker.com/get-started/get-docker/'
                elif command -v xdg-open >/dev/null; then xdg-open 'https://docs.docker.com/get-started/get-docker/' >/dev/null 2>&1 || true; fi ;;
            2) ;;
            *) exit 1 ;;
        esac
    done
}

ensure_engine() {
    if engine_ready; then return; fi
    say 'Docker is installed, but its engine is not ready. Trying the supported startup mechanism.'
    case "$(uname -s)" in
        Darwin) open -g -a Docker || true ;;
        Linux)
            if command -v systemctl >/dev/null 2>&1; then
                systemctl --user start docker >/dev/null 2>&1 || true
                if ! engine_ready; then
                    ask 'Start the Docker system service using sudo? [y/N]: '
                    if [[ "$REPLY" == y || "$REPLY" == Y ]]; then sudo systemctl start docker || true; fi
                fi
            fi ;;
    esac
    local deadline=$((SECONDS + 90))
    until engine_ready; do
        if (( SECONDS >= deadline )); then
            say 'Docker did not become ready. Open Docker Desktop or start Docker Engine, then retry.' >&2
            return 1
        fi
        sleep 2
    done
}

engine_ready() {
    # docker info itself can hang against an unhealthy Desktop pipe. Bound each
    # CLI probe without relying on GNU timeout (absent on a stock macOS host).
    docker info >/dev/null 2>&1 &
    local probe_pid=$!
    local probe_deadline=$((SECONDS + 5))
    while kill -0 "$probe_pid" 2>/dev/null; do
        if (( SECONDS >= probe_deadline )); then
            kill "$probe_pid" 2>/dev/null || true
            wait "$probe_pid" 2>/dev/null || true
            return 1
        fi
        sleep 1
    done
    wait "$probe_pid"
}

find_docker
ensure_engine
if $stop; then
    while IFS= read -r id; do
        [[ -z "$id" ]] || docker stop --time 20 "$id"
    done < <(docker ps -q --filter label=com.docker.compose.project=personal-contact-intelligence --filter label=com.docker.compose.service=bot)
    say 'Project bots stopped. Database and volumes preserved.'
    exit 0
fi
say 'PARLEY / Personal Contact Intelligence'
say '[1/5] Checking Docker, Compose and project files'
docker compose version --short >/dev/null || { say 'Docker Compose v2 is required.' >&2; exit 1; }
for required in compose.launch.yaml docker/launcher.env Dockerfile pcintel/launcher_protocol.py; do
    [[ -f "$root/$required" ]] || { say "Missing project file: $required" >&2; exit 1; }
done
"${compose[@]}" config --quiet
free_kb="$(df -Pk "$root" | awk 'NR == 2 {print $4}')"
if [[ "$free_kb" =~ ^[0-9]+$ ]] && (( free_kb < 1048576 )); then
    say 'Less than 1 GiB free on the project filesystem; free disk space before building.' >&2; exit 1
fi
say 'No host TCP ports are required; PostgreSQL uses a private Unix socket.'
docker system df
"${compose[@]}" ps --all
if $check; then say 'Environment check passed. No credentials requested or API calls made.'; exit 0; fi
running="$(docker ps -q --filter label=com.docker.compose.project=personal-contact-intelligence --filter label=com.docker.compose.service=bot)"
if [[ -n "$running" ]]; then
    say 'A project bot is already running. Use ./stop.sh before starting another copy.' >&2; exit 1
fi
if docker container inspect parley-bot >/dev/null 2>&1; then
    label="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' parley-bot)"
    if [[ "$label" != personal-contact-intelligence ]]; then
        say 'Container name parley-bot belongs to another project; nothing was stopped.' >&2; exit 1
    fi
    docker rm parley-bot >/dev/null
fi
if ! $no_build; then "${compose[@]}" build; fi
"${compose[@]}" up -d --wait --wait-timeout 120 db

choose_provider() {
    ask '[1] DeepSeek [2] OpenAI [3] Claude [4] Grok [5] Compatible HTTPS [6] No AI [7] Локальная нейросеть (Ollama) [8] Local compatible: '
    case "$REPLY" in
        1) selected_provider=deepseek ;;
        2) selected_provider=openai ;;
        3) selected_provider=anthropic ;;
        4) selected_provider=xai ;;
        5) selected_provider=compatible ;;
        6|'') selected_provider=off ;;
        7) selected_provider=ollama ;;
        8) selected_provider=local_compatible ;;
        *) say 'Select a number from 1 to 8.' >&2; return 2 ;;
    esac
}

collect_provider() {
    selected_model=''; selected_key=''; selected_base=''
    if [[ "$selected_provider" == off ]]; then return; fi
    if [[ "$selected_provider" != ollama && "$selected_provider" != local_compatible ]]; then
        if ! secret "API key for $selected_provider (hidden): "; then return 2; fi
        selected_key=$REPLY; REPLY=''
    fi
    if [[ "$selected_provider" == ollama ]]; then
        say 'Ollama stays local; no API key or cloud fallback. Model downloads require a separate confirmation.'
        ask 'Ollama endpoint: [1] Managed Docker service (recommended) [2] Already on this host [3] Custom local URL: '
        case "$REPLY" in
            1|'')
                selected_base='http://ollama:11434/api'
                if [[ -z "$(docker image ls -q "$ollama_image")" ]]; then
                    say 'Managed Ollama requires an image download of about 3.4 GB (amd64; arm64 about 2.8 GB), plus model storage.'
                    ask 'Download the pinned Ollama image now? [y/N]: '
                    if [[ "$REPLY" != y && "$REPLY" != Y ]]; then return 2; fi
                fi
                "${compose[@]}" --profile local-ai up -d --wait --wait-timeout 180 ollama || return 2 ;;
            2) selected_base='http://host.docker.internal:11434/api'; say 'Host Ollama must be reachable from Docker. A Linux loopback-only listener may require a private route; Docker Desktop uses host.docker.internal.' ;;
            3) ask 'Local Ollama API URL: '; selected_base=$REPLY ;;
            *) say 'Select endpoint option 1, 2 or 3.' >&2; return 2 ;;
        esac
        if [[ "$selected_base" == 'http://ollama:11434/api' ]]; then managed_ollama=true; else managed_ollama=false; fi
    fi
    if [[ "$selected_provider" == local_compatible ]]; then
        say 'Local LM Studio/llama.cpp/vLLM: use an endpoint reachable from the app container.'
        ask 'Local compatible base URL [http://host.docker.internal:1234/v1]: '
        selected_base=${REPLY:-http://host.docker.internal:1234/v1}
    fi
    if [[ "$selected_provider" == compatible ]]; then
        ask 'Official compatible HTTPS base URL (no credentials/query): '; selected_base=$REPLY
    fi
    local_catalog=''
    recommended_local_model=''
    if [[ "$selected_provider" == ollama ]]; then
        if ! local_catalog="$(
            printf '%s\n' "$token" ollama '' '' "$selected_base" off '' '' '' no |
                "${compose[@]}" run --rm -T --no-deps bot python -m pcintel launcher-local-info --bootstrap-lines
        )"; then say 'Local model catalog could not be read.' >&2; return 2; fi
        while IFS='|' read -r kind value size ram license; do
            if [[ "$kind" == MODEL ]]; then
                if [[ -z "$recommended_local_model" ]]; then recommended_local_model=$value; fi
                printf 'Local model: %s; approximate download up to %s bytes; suggested RAM %s GiB; license %s\n' "$value" "$size" "$ram" "$license"
            elif [[ "$kind" == MEMORY ]]; then
                printf 'App-container memory: total %s bytes, available %s bytes; CPUs %s. No VRAM capacity is assumed.\n' "$value" "$size" "$ram"
            fi
        done <<< "$local_catalog"
        say 'The smallest catalog model is recommended for CPU latency. Low RAM can cause swapping or failure.'
    fi
    while true; do
        if [[ "$selected_provider" == compatible || "$selected_provider" == local_compatible ]]; then
            ask 'Model: [1] Detect from API [2] Available from API [3] Manual ID [4] Choose another provider: '
        else
            ask 'Model: [1] Recommended [2] Available from API [3] Manual ID [4] Choose another provider: '
        fi
        case "$REPLY" in
            1|'')
                if [[ "$selected_provider" == compatible || "$selected_provider" == local_compatible ]]; then
                    if select_api_model true; then break; fi
                elif [[ "$selected_provider" == ollama ]]; then selected_model=$recommended_local_model; break
                elif select_api_model true recommended; then break; fi ;;
            2) if select_api_model false; then break; fi ;;
            3) if read_model_id; then break; fi ;;
            4) return 2 ;;
            *) say 'Select model option 1, 2, 3 or 4.' >&2 ;;
        esac
        say 'No model selected. Retry, enter an explicit ID, or choose another provider; the Telegram token is retained.'
    done
    if [[ "$selected_provider" == ollama ]]; then prepare_local_model || return 2; fi
}

read_model_id() {
    local LC_ALL=C
    ask 'Model ID: '
    if [[ ! "$REPLY" =~ ^[A-Za-z0-9_./:@+-]{1,200}$ || "$REPLY" == "$token" || ( -n "$selected_key" && "$REPLY" == "$selected_key" ) ]]; then
        say 'Enter a nonempty model ID (letters, digits, dot, slash, colon, underscore or hyphen).' >&2
        return 1
    fi
    selected_model=$REPLY
}

select_api_model() {
    local auto_single=$1 model_list model_id count index
    local -a recommendation_args=()
    if [[ "${2:-}" == recommended ]]; then recommendation_args=(--recommended); fi
    local LC_ALL=C
    local -a available_models=()
    say 'Requesting model IDs from this provider (no generation charge).'
    if ! model_list="$(
        printf '%s\n' "$token" "$selected_provider" '' "$selected_key" "$selected_base" off '' '' '' no |
            "${compose[@]}" run --rm -T --no-deps bot python -m pcintel launcher-models --bootstrap-lines "${recommendation_args[@]}"
    )"; then
        say 'Model discovery failed. Check the endpoint and server, or enter an explicit model ID.' >&2
        return 1
    fi
    while IFS= read -r model_id; do
        if [[ "$model_id" =~ ^[A-Za-z0-9_./:@+-]{1,200}$ && "$model_id" != "$token" && ( -z "$selected_key" || "$model_id" != "$selected_key" ) ]]; then
            available_models+=("$model_id")
        fi
    done <<< "$model_list"
    count=${#available_models[@]}
    if (( count == 0 )); then
        say 'No available models were reported. Load a model in LM Studio/llama.cpp/vLLM or the selected server first, then retry. No download was started.'
        return 1
    fi
    if [[ "$auto_single" == true && "$count" -eq 1 ]]; then
        selected_model=${available_models[0]}
        say "Selected available model: $selected_model"
        return 0
    fi
    index=1
    for model_id in "${available_models[@]}"; do printf '[%s] %s\n' "$index" "$model_id"; index=$((index + 1)); done
    ask 'Model number (or 0 for manual ID): '
    if [[ "$REPLY" == 0 ]]; then read_model_id; return $?; fi
    if [[ "$REPLY" =~ ^[0-9]{1,3}$ ]] && (( 10#$REPLY >= 1 && 10#$REPLY <= count )); then
        selected_model=${available_models[$((10#$REPLY - 1))]}
        return 0
    fi
    say 'Choose a number from the displayed list or enter 0 for a manual ID.' >&2
    return 1
}

prepare_local_model() {
    if ! installed_models="$(
        printf '%s\n' "$token" ollama "$selected_model" '' "$selected_base" off '' '' '' no |
            "${compose[@]}" run --rm -T --no-deps bot python -m pcintel launcher-models --bootstrap-lines
    )"; then say 'Ollama is unreachable; check the selected endpoint.' >&2; return 2; fi
    installed=false
    while IFS= read -r model_id; do if [[ "$model_id" == "$selected_model" ]]; then installed=true; fi; done <<< "$installed_models"
    if $installed; then return; fi
    download_bytes=''; suggested_ram=''; model_license=''
    while IFS='|' read -r kind value size ram license; do
        if [[ "$kind" == MODEL && "$value" == "$selected_model" ]]; then download_bytes=$size; suggested_ram=$ram; model_license=$license; fi
    done <<< "$local_catalog"
    if [[ -z "$download_bytes" ]]; then
        say 'This manual model is not installed. Install it in Ollama explicitly, or choose a catalog model for a bounded download.' >&2
        return 2
    fi
    printf 'Model %s is not installed. Download approximately up to %s bytes; suggested RAM %s GiB; license %s.\n' "$selected_model" "$download_bytes" "$suggested_ram" "$model_license"
    say 'This downloads model weights from Ollama; contact data is not sent. Managed Ollama temporarily gets registry network access, then returns to the internal network.'
    ask 'Download this model now? [y/N]: '
    if [[ "$REPLY" != y && "$REPLY" != Y ]]; then return 2; fi
    if $managed_ollama; then
        pull_network_open=true
        if ! "${compose[@]}" -f "$root/compose.ollama-pull.yaml" --profile local-ai up -d --wait --wait-timeout 180 ollama; then
            "${compose[@]}" --profile local-ai up -d --wait --wait-timeout 180 ollama || exit 1
            pull_network_open=false
            return 2
        fi
    fi
    pull_ok=false
    if printf '%s\n' "$token" ollama "$selected_model" '' "$selected_base" off '' '' '' no |
        "${compose[@]}" run --rm -T --no-deps bot python -m pcintel launcher-pull --confirm-download --bootstrap-lines; then pull_ok=true; fi
    if $managed_ollama; then
        "${compose[@]}" --profile local-ai up -d --wait --wait-timeout 180 ollama || exit 1
        pull_network_open=false
    fi
    if ! $pull_ok; then say 'Model download failed; base network restored. Retry or choose an already installed model.' >&2; return 2; fi
}

while true; do
    say '[2/5] Telegram token from @BotFather (Bot Token, not API ID/hash)'
    secret 'Telegram Bot Token (hidden): '; token=$REPLY; REPLY=''
    if [[ ! "$token" =~ ^[0-9]{5,20}:[A-Za-z0-9_-]{20,}$ ]]; then
        say 'Token format is invalid; copy the Bot Token from @BotFather.' >&2; continue
    fi
    say '[3/5] Optional AI provider (per-user consent still required in Telegram)'
    while true; do
        selected_provider=off
        if ! $offline; then choose_provider || continue; fi
        if collect_provider; then break; fi
        say 'Returning to provider selection; the Telegram token is retained.'
    done
    provider=$selected_provider; model=$selected_model; api_key=$selected_key; base=$selected_base
    backup=off; backup_model=''; backup_key=''; backup_base=''; live=no
    if [[ "$provider" != off && "$provider" != ollama && "$provider" != local_compatible ]]; then
        ask 'Add a fallback provider and allow one alternate attempt on provider failure? [y/N]: '
        if [[ "$REPLY" == y || "$REPLY" == Y ]]; then
            choose_provider || continue
            if [[ "$selected_provider" == "$provider" ]]; then
                say 'Fallback must be a different provider.' >&2; continue
            fi
            collect_provider || continue
            backup=$selected_provider; backup_model=$selected_model; backup_key=$selected_key; backup_base=$selected_base
        fi
        say 'Optional LIVE check sends short fictional search/extraction tasks and can incur API charges.'
        ask 'Run those provider checks now? [y/N]: '
        if [[ "$REPLY" == y || "$REPLY" == Y ]]; then live=yes; fi
    fi
    selected_key=''; REPLY=''
    change_settings=false
    while true; do
        say '[4/5] Telegram getMe, runtime configuration and optional provider validation'
        say '[5/5] Starting application; wait for its readiness message. Ctrl+C stops this bot.'
        owns_bot=true
        set +e
        printf '%s\n' "$token" "$provider" "$model" "$api_key" "$base" "$backup" "$backup_model" "$backup_key" "$backup_base" "$live" |
            "${compose[@]}" run --rm -T --no-deps --name parley-bot --label "parley.launch.session=$session_id" bot python -m pcintel launch --bootstrap-lines
        result=$?
        set -e
        if (( result != 2 && result != 3 )); then break; fi
        if (( result == 3 )); then
            say 'Telegram network check failed; credentials retained in memory. Check the network, then retry without re-entering keys.'
        else
            say 'Startup failed; credentials retained in memory. Read the stage/code above before choosing the next step.'
            if [[ "$live" == yes ]]; then say 'Retrying also repeats optional LIVE provider checks and may incur API charges.'; fi
        fi
        while true; do
            ask '[1] Retry same configuration [2] Change settings [3] Exit: '
            case "$REPLY" in
                1) break ;;
                2) change_settings=true; break ;;
                3|'') break ;;
                *) say 'Select 1, 2 or 3.' ;;
            esac
        done
        if [[ "$REPLY" != 1 ]]; then break; fi
    done
    token=''; api_key=''; backup_key=''
    if $change_settings; then continue; fi
    exit "$result"
done
