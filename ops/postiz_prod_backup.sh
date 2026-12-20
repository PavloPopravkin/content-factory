#!/usr/bin/env bash
# S2 logical backup of the Postiz Compose project. Use the factory's working
# directory and CF_TENANTS_ROOT setting, and run from a trusted checkout.
# Usage: postiz_prod_backup.sh [--apply] [--target DIR] [--factory-db FILE] | --verify DIR
# Verification uses the local postgres:17-alpine and postgres:16 images.
set +x
set -euo pipefail
umask 077
ulimit -c 0
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock

readonly DEFAULT_TARGET=/secure/backups/postiz
readonly MIN_KIB=12582912  # 12 GiB
readonly BUDGET=1800 CLEANUP_RESERVE=20
readonly JOB_LABEL=io.content-factory.postiz-backup.job
readonly WORK_PREFIX=.postiz-backup-work
readonly POSTIZ_IMAGE=postgres:17-alpine TEMPORAL_IMAGE=postgres:16
readonly RESTORE_DATA=/var/lib/postgresql/data
readonly -a ISOLATED_RUN=(docker run --rm --network none --pull never --log-driver none --read-only --ulimit core=0)
readonly INSPECT='{{.Id}} {{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}} {{.Config.Image}}'
readonly UPLOADS='{{range .Mounts}}{{if eq .Destination "/uploads"}}{{println .Type}}{{if eq .Type "volume"}}{{println .Name}}{{else}}{{println .Source}}{{end}}{{end}}{{end}}'
readonly TABLE_COUNT="SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                    AND d.objid = c.oid AND d.deptype = 'e')"
# shellcheck disable=SC2016
readonly RESTORE_SESSION='
    umask 077
    initdb -D "$1/db" --username=postgres --auth=trust --locale=C --encoding=UTF8
    exec postgres -D "$1/db" -c listen_addresses=127.0.0.1 -c unix_socket_directories= -c dynamic_shared_memory_type=mmap
'

die() {
    printf 'Refused: %s\n' "$1" >&2
    exit "${2:-1}"
}

usage() {
    printf '%s\n' 'Usage: postiz_prod_backup.sh [--apply] [--target DIR] [--factory-db FILE] | --verify DIR'
}

mode=dry target=$DEFAULT_TARGET factory_sqlite=''
while (( $# )); do
    case "$1" in
        --apply) [[ $mode == dry ]] || die 'select one mode' 2; mode=apply ;;
        --verify)
            [[ $mode == dry && $target == "$DEFAULT_TARGET" && -z $factory_sqlite && $# == 2 && -n $2 ]] || die '--verify requires one directory' 2
            mode=verify target=$2
            shift
            ;;
        --target)
            [[ $# -ge 2 && -n $2 ]] || die '--target requires a directory' 2
            target=$2
            shift
            ;;
        --factory-db|--factory-sqlite)
            [[ $# -ge 2 && -n $2 && -z $factory_sqlite ]] || die "$1 requires one selected file" 2
            factory_sqlite=$2
            shift
            ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done

# Dry run shows shell-escaped commands. Placeholders stand for values only Docker can discover.
plan_command() {
    printf 'DRY'
    printf ' %q' "$@"
}

plan() {
    plan_command "$@"
    printf '\n'
}

plan_output() {
    local output=$1
    shift
    plan_command "$@"
    printf ' > %q\n' "$output"
}

preview() {
    if [[ $mode == dry ]]; then plan "$@"; fi
}

work=''
child=''
launching_child=0
interrupted=0
publication_identity=''
deadline=$((SECONDS + BUDGET))

run_child() {
    local rc=0
    # The explicit stdin redirection keeps pipe/file stdin for docker exec -i.
    launching_child=1
    "$@" <&0 2>/dev/null &
    child=$!
    launching_child=0
    if (( interrupted )); then exit "$interrupted"; fi
    wait "$child" || rc=$?
    child=''
    return "$rc"
}

interrupt() {
    interrupted=$1
    if (( ! launching_child )); then exit "$interrupted"; fi
}

run_timed() {
    local limit=$1
    shift
    (( limit > 0 )) || return 124
    run_child timeout -k 2 "$limit" "$@"
}

bounded() {
    run_timed "$((deadline - SECONDS - CLEANUP_RESERVE))" "$@"
}

metadata() {
    local left=$((deadline - SECONDS - 3))
    (( left > 5 )) && left=5
    run_timed "$left" "$@"
}

guard() {
    local rc=0 canonical identity
    canonical=$(metadata realpath -e -- "$tenant_setting") &&
        identity=$(metadata stat -Lc '%d:%i' -- "$canonical") &&
        [[ $canonical == "$tenant_root" && $identity == "$tenant_identity" ]] ||
        die 'Shabbat check failed: factory tenant root changed or is unavailable' 10
    preview python3 "$helper" guard "$tenant_root" "$1" "$2"
    metadata python3 "$helper" guard "$tenant_root" "$1" "$2" || rc=$?
    case "$rc" in
        0) ;;
        10) die 'Shabbat window overlaps this run' 10 ;;
        *) die 'Shabbat check failed or cutoff reached' 10 ;;
    esac
}

disk_check() {
    local free report df_args=(df -Pk -- "$1")
    preview "${df_args[@]}"
    report=$(metadata "${df_args[@]}") || die 'cannot read free disk space'
    free=$(awk 'END {print $4}' <<< "$report")
    [[ $free =~ ^[0-9]+$ ]] || die 'cannot read free disk space'
    (( free >= MIN_KIB )) || die "under 12 GiB free at ${1##*/} (${free} KiB)"
}

# Both the mount and the nearest existing path must resolve to the very same
# mount ID. This also rejects nested mounts and paths outside encrypted storage.
secure_mount() {
    local mount device filesystem root mount_path extra type
    preview findmnt -rn -o ID,MAJ:MIN,FSTYPE,FSROOT,TARGET --mountpoint /secure
    mount=$(metadata findmnt -rn -o ID,MAJ:MIN,FSTYPE,FSROOT,TARGET --mountpoint /secure) ||
        die '/secure must be a mounted encrypted filesystem'
    read -r secure_id device filesystem root mount_path extra <<< "$mount"
    [[ $mount != *$'\n'* && $secure_id =~ ^[0-9]+$ && $device =~ ^[0-9]+:[0-9]+$ &&
       $filesystem =~ ^(ext4|xfs)$ && $root == / && $mount_path == /secure && -z $extra ]] ||
        die 'cannot establish /secure filesystem identity'
    preview lsblk -dnro TYPE -- "/dev/block/$device"
    type=$(metadata lsblk -dnro TYPE -- "/dev/block/$device") ||
        die 'cannot determine /secure encryption'
    [[ $type == crypt ]] || die '/secure is not backed directly by a dm-crypt device'
    check_same_mount "$1" || die 'backup path must stay on the encrypted /secure mount'
}

check_same_mount() {
    local path=$1 actual
    [[ $path == /* ]] || path=$PWD/$path
    actual=$(metadata findmnt -rn -o ID --target "$path") || return 1
    [[ $actual == "$secure_id" ]]
}

check_factory_source() {
    local canonical path links
    canonical=$(metadata realpath -e -- "$factory_sqlite") || die 'selected factory SQLite source is missing or unreadable'
    [[ $canonical == "$factory_sqlite" && -f $factory_sqlite && -r $factory_sqlite ]] ||
        die 'selected factory SQLite source is noncanonical or unreadable'
    for path in "$factory_sqlite" "$factory_sqlite-wal" "$factory_sqlite-shm" "$factory_sqlite-journal"; do
        if [[ ! -e $path && ! -L $path && $path != "$factory_sqlite" ]]; then continue; fi
        [[ -f $path && ! -L $path ]] || die 'invalid factory SQLite file or sidecar'
        links=$(metadata stat -c '%h' -- "$path") || die 'cannot identify factory SQLite file or sidecar'
        [[ $links == 1 ]] || die 'invalid factory SQLite file or sidecar'
        check_same_mount "$path" || die 'factory SQLite source and sidecars must stay on the encrypted /secure mount'
    done
}

private_dir() {
    local info
    [[ -d $1 && ! -L $1 ]] || return 1
    info=$(metadata stat -c '%a:%u' -- "$1") || return 1
    [[ $info == "700:$EUID" ]]
}

private_file() {
    local info
    [[ -f $1 && ! -L $1 && -s $1 ]] || return 1
    info=$(metadata stat -c '%a:%u:%h' -- "$1") || return 1
    [[ $info == "600:$EUID:1" ]]
}

# Production identifiers are obtained from filtered inspect, never from Compose or .Config.Env.
production_id() {
    local record id running project image
    record=$(metadata docker inspect --type container --format "$INSPECT" "$1") ||
        die "missing production container $1"
    read -r id running project image <<< "$record"
    [[ $id =~ ^[a-f0-9]{64}$ && $running == true && $project == postiz && -n $image &&
       $image == "${2:-$image}" ]] ||
        die "missing, stopped, or unexpected production container $1"
    printf '%s\n' "$id"
}

production_pg() {
    local container=$1 left=$((deadline - SECONDS - CLEANUP_RESERVE - 5))
    shift
    (( left > 0 )) || return 124
    # Give the lease supervisor time to reap its children and return proof.
    run_child timeout -k 8 "$((left + 8))" python3 "$helper" pg_dump \
        "$work/pg-exec-unconfirmed" "$container" "$job_id" "$left" "$@"
}

# A work directory is owned only if its private marker matches its exact UUID.
# Docker removals additionally require the matching job label and expected name.
owned_work() {
    local dir=$1 id=$2 marker
    [[ $id =~ ^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$ ]] &&
        private_dir "$dir" && check_same_mount "$dir" && private_file "$dir/owner" &&
        check_same_mount "$dir/owner" &&
        IFS= read -r marker < "$dir/owner" && [[ $marker == "$JOB_LABEL=$id root=$root_identity" ]]
}

remove_job_containers() {
    local id=$1 run_step=$2 only=${3:-} ids container details name label
    ids=$("$run_step" docker container ls --all --quiet --no-trunc --filter "label=$JOB_LABEL=$id") ||
        return 1
    [[ -n $ids ]] || return 0
    while IFS= read -r container; do
        [[ $container =~ ^[a-f0-9]{64}$ ]] || return 1
        details=$("$run_step" docker inspect --type container --format \
            "{{.Name}} {{index .Config.Labels \"$JOB_LABEL\"}}" "$container") || return 1
        read -r name label <<< "$details"
        [[ $label == "$id" ]] || return 1
        case "$name" in
            "/cf-postiz-archive-$id"|"/cf-postiz-restore-$id-postiz"|"/cf-postiz-restore-$id-temporal-temporal") ;;
            *) return 1 ;;
        esac
        if [[ -z $only || $name == "/$only" ]]; then
            "$run_step" docker rm -fv "$container" >/dev/null || return 1
        fi
    done <<< "$ids"
}

reap_work() {
    local dir=$1 run_step=$2 id=${1##*.} entry
    owned_work "$dir" "$id" || return 1
    if [[ -e $dir/pg-exec-unconfirmed || -L $dir/pg-exec-unconfirmed ]]; then
        printf 'WARNING: cannot prove production pg_dump stopped. Review %s/pg-exec-unconfirmed\n' "$dir" >&2
        return 1
    fi
    for entry in "$dir"/* "$dir"/.[!.]* "$dir"/..?*; do
        case "${entry##*/}" in
            owner|events|artifacts.sha256|generation|scratch) check_same_mount "$entry" || return 1 ;;
            *) return 1 ;;
        esac
    done
    remove_job_containers "$id" cleanup_step || return 1
    # Keep the owner marker until any interrupted recursive deletion can be
    # resumed safely by the next lock holder.
    "$run_step" rm -rf --one-file-system -- "$dir/generation" "$dir/scratch" || return 1
    "$run_step" rm -f -- "$dir/events" "$dir/artifacts.sha256" || return 1
    # shellcheck disable=SC2016
    "$run_step" bash -ec 'rm -- "$1/owner"; rmdir -- "$1"' bash "$dir"
}

cleanup_step() {
    local left=$((deadline - SECONDS - 2))
    (( left > 3 )) && left=3
    run_timed "$left" "$@"
}

rollback_publication() {
    [[ -n $publication_identity ]] || return 0
    local published=$target/$stamp
    # If rename did not happen, leave any existing timestamp directory alone.
    if [[ -e $work/generation || -L $work/generation ]]; then
        private_dir "$work/generation" &&
            [[ $(metadata stat -c '%d:%i' -- "$work/generation") == "$publication_identity" ]]
        return
    fi
    owned_work "$work" "$job_id" && private_dir "$published" && check_same_mount "$published" &&
        [[ $(metadata stat -c '%d:%i' -- "$target") == "$root_identity" &&
           $(metadata stat -c '%d:%i' -- "$published") == "$publication_identity" ]] || return 1
    if [[ -e $published/receipt.json ]]; then
        private_file "$published/receipt.json" && check_same_mount "$published/receipt.json" &&
            cleanup_step mv -nT -- "$published/receipt.json" "$published/.pending-receipt" &&
            [[ ! -e $published/receipt.json ]] || return 1
    fi
    cleanup_step mv -nT -- "$published" "$work/generation" &&
        [[ ! -e $published && ! -L $published ]] && cleanup_step sync -- "$target"
}

cleanup() {
    local rc=$? retain_work=0
    trap '' TERM INT HUP
    interrupted=0
    if [[ -n $child ]]; then
        kill -TERM "$child" 2>/dev/null || :
        wait "$child" 2>/dev/null || :
        child=''
    fi
    if ! rollback_publication; then
        printf 'WARNING: publication rollback could not be confirmed for %s/%s\n' "$target" "$stamp" >&2
        retain_work=1
        (( rc != 0 )) || rc=1
    fi
    if [[ -n $work ]] && { (( retain_work )) || ! reap_work "$work" cleanup_step; }; then
        printf 'Cleanup deferred for %s\n' "${work##*/}" >&2
        (( rc != 0 )) || rc=1
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'interrupt 130' INT
trap 'interrupt 143' TERM
trap 'interrupt 129' HUP

lock_target() {
    local path=$1
    private_dir "$path" && check_same_mount "$path" ||
        die 'backup root must be owned by this user with mode 0700 on /secure'
    exec {lock}<"$path"
    flock -n "$lock" || die 'another backup or verification holds the target lock'
    root_identity=$(metadata stat -Lc '%d:%i' -- "/proc/self/fd/$lock") || die 'cannot identify locked backup root'
    [[ $root_identity == "$(metadata stat -c '%d:%i' -- "$path")" ]] || die 'backup root changed during locking'
}

prepare_work() {
    local root=$1 old
    for old in "$root/$WORK_PREFIX".*; do
        if owned_work "$old" "${old##*.}"; then
            reap_work "$old" bounded || die "could not clean up stale work ${old##*/}"
        fi
    done
    read -r job_id < /proc/sys/kernel/random/uuid
    [[ $job_id =~ ^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$ ]] || die 'cannot name backup work'
    local dir=$root/$WORK_PREFIX.$job_id
    mkdir -m 700 -- "$dir"
    install -m 600 -- /dev/null "$dir/owner"
    printf '%s=%s root=%s\n' "$JOB_LABEL" "$job_id" "$root_identity" > "$dir/owner"
    work=$dir
    mkdir -m 700 -- "$work/scratch"
    install -m 600 -- /dev/null "$work/scratch/result"
}

# All names are fixed before opening files or comparing checksums. No paths are
# taken from any manifest supplied to --verify.
backup_files() {
    local file
    files=(postiz.dump temporal-temporal.dump uploads.tar)
    if [[ -e factory.sqlite3 || -L factory.sqlite3 ]]; then files+=(factory.sqlite3); fi
    for file in "${files[@]}"; do
        private_file "$file" && check_same_mount "$file" || die "missing or invalid backup file $file"
    done
}

capture_time() {
    metadata date -u +%FT%T.%NZ
}

record_interval() {
    local end
    end=$(capture_time) || die 'cannot record component finish time'
    printf '%s %s %s %s\n' "$1" "$2" "$3" "$end" >> "$work/events"
}

refresh_cutoff() {
    local current
    current=$(metadata date +%s) || die 'cannot determine the time'
    [[ $current =~ ^[0-9]+$ ]] || die 'cannot determine the time'
    (( current >= now && current < cutoff && SECONDS < deadline - CLEANUP_RESERVE )) ||
        die 'backup deadline reached'
    guard "$current" "$cutoff"
}

preview_backup() {
    plan docker inspect --type container --format "$INSPECT" postiz
    plan docker inspect --type container --format "$INSPECT" postiz-postgres
    plan docker inspect --type container --format "$INSPECT" temporal-postgresql
    plan docker inspect --type container --format "$UPLOADS" postiz
    plan mkdir -p -m 700 -- "$target"
    plan flock -n '<target-directory-fd>'
    plan df -Pk -- "$target"
    plan_output '<work>/generation/postiz.dump' python3 "$helper" pg_dump '<warning-file>' '<postiz-db-id>' '<job-id>' '<seconds-left>'
    plan_output '<work>/generation/temporal-temporal.dump' python3 "$helper" pg_dump '<warning-file>' '<temporal-id>' '<job-id>' '<seconds-left>' temporal
    plan docker volume inspect '<uploads-volume>'
    plan_output '<work>/generation/uploads.tar' "${ISOLATED_RUN[@]}" --name '<archive-container>' \
        -v '<uploads-volume>:/u:ro,nocopy' \
        --entrypoint timeout "$POSTIZ_IMAGE" -k 2 '<seconds-left>' tar -cf - -C /u .
    plan_output '<work>/generation/uploads.tar' "${ISOLATED_RUN[@]}" --name '<archive-container>' \
        --mount 'type=bind,source=<uploads-bind>,target=/u,readonly,bind-recursive=readonly' \
        --entrypoint timeout "$POSTIZ_IMAGE" -k 2 '<seconds-left>' tar -cf - -C /u .
    if [[ -n $factory_sqlite ]]; then
        plan python3 "$helper" snapshot-sqlite "$factory_sqlite" '<work>/generation/factory.sqlite3'
        plan python3 "$helper" verify-sqlite '<work>/generation/factory.sqlite3' '<work>/scratch'
    else
        printf '%s\n' 'DRY factory_sqlite absent: no durable source selected'
    fi
    plan docker exec '<isolated-restore-container-with-encrypted-scratch>' pg_restore --exit-on-error
    plan python3 "$helper" verify-uploads '<work>/generation/uploads.tar' '<work>/scratch'
    plan_output SHA256SUMS sha256sum -- '<artifacts>' receipt.json
    plan mv -nT -- '<pending-generation>' "$target/$stamp"
    plan sync -- "$target"
    plan mv -nT -- "$target/$stamp/.pending-receipt" "$target/$stamp/receipt.json"
    printf '%s\n' 'DRY verified_partial only: temporal_visibility absent; prior generations retained'
}

create_backup() {
    local postiz postiz_db temporal mount canonical started file checked_at runtime
    local mount_fields=() mount_args=()
    postiz=$(production_id postiz)
    postiz_db=$(production_id postiz-postgres "$POSTIZ_IMAGE")
    temporal=$(production_id temporal-postgresql "$TEMPORAL_IMAGE")
    mount=$(metadata docker inspect --type container --format "$UPLOADS" "$postiz") ||
        die 'cannot inspect Postiz uploads'
    mapfile -t mount_fields <<< "$mount"
    (( ${#mount_fields[@]} == 2 )) || die 'expected one /uploads mount'
    case "${mount_fields[0]}" in
        volume)
            [[ ${mount_fields[1]} =~ ^[A-Za-z0-9][A-Za-z0-9_.-]+$ ]] || die 'invalid uploads volume'
            metadata docker volume inspect "${mount_fields[1]}" >/dev/null || die 'uploads volume missing'
            mount_args=(-v "${mount_fields[1]}:/u:ro,nocopy")
            ;;
        bind)
            canonical=$(metadata realpath -e -- "${mount_fields[1]}") || die 'invalid uploads bind source'
            [[ $canonical == "${mount_fields[1]}" && $canonical != / &&
               $canonical != *[\",]* && -d $canonical ]] || die 'invalid uploads bind source'
            mount_args=(--mount "type=bind,source=$canonical,target=/u,readonly,bind-recursive=readonly")
            ;;
        *) die 'unsupported /uploads mount type' ;;
    esac

    # shellcheck disable=SC2174
    mkdir -p -m 700 -- "$target"
    lock_target "$target"
    [[ ! -e $target/$stamp && ! -L $target/$stamp ]] || die 'backup timestamp already exists'
    disk_check "$target"
    prepare_work "$target"
    mkdir -m 700 -- "$work/generation"
    cd -- "$work/generation"
    for file in postiz.dump temporal-temporal.dump uploads.tar receipt.json SHA256SUMS; do
        install -m 600 -- /dev/null "$file"
    done

    started=$(capture_time)
    production_pg "$postiz_db" > postiz.dump || die 'pg_dump failed for postiz.dump'
    record_interval postiz_sql capture "$started"

    started=$(capture_time)
    production_pg "$temporal" temporal > temporal-temporal.dump || die 'pg_dump failed for temporal-temporal.dump'
    record_interval temporal_history capture "$started"

    started=$(capture_time)
    runtime=$((deadline - SECONDS - CLEANUP_RESERVE - 5))
    (( runtime > 0 )) || die 'no time left for uploads capture'
    mkdir -m 700 -- "$work/scratch/archive"
    bounded "${ISOLATED_RUN[@]}" --name "cf-postiz-archive-$job_id" --label "$JOB_LABEL=$job_id" \
        "${mount_args[@]}" --mount "type=bind,source=$work/scratch/archive,target=$RESTORE_DATA,readonly,bind-recursive=disabled" \
        --entrypoint timeout "$POSTIZ_IMAGE" \
        -k 2 "$runtime" tar -cf - -C /u . > uploads.tar ||
        die 'tar failed for uploads.tar'
    record_interval postiz_uploads capture "$started"

    if [[ -n $factory_sqlite ]]; then
        check_factory_source
        install -m 600 -- /dev/null factory.sqlite3
        started=$(capture_time)
        bounded env "TMPDIR=$work/scratch" python3 "$helper" snapshot-sqlite "$factory_sqlite" factory.sqlite3 ||
            die 'factory SQLite capture failed'
        record_interval factory_sqlite capture "$started"
    fi

    backup_files
    bounded sha256sum -- "${files[@]}" > "$work/artifacts.sha256" || die 'failed to checksum artifacts'
    verify_components
    checked_at=$(capture_time)
    bounded python3 "$helper" write-receipt "$work/events" "$work/artifacts.sha256" "$stamp" "$checked_at" > receipt.json ||
        die 'failed to write component receipts'
    cat -- "$work/artifacts.sha256" > SHA256SUMS
    bounded sha256sum -- receipt.json >> SHA256SUMS || die 'failed to checksum receipt'
    check_generation "$stamp"
    bounded mv -nT -- receipt.json .pending-receipt || die 'failed to stage receipt'
    bounded sync -- "${files[@]}" SHA256SUMS .pending-receipt . || die 'failed to sync backup files'
    disk_check "$target"
    refresh_cutoff

    # A timestamp directory is eligible for verification only once its parent
    # has been synced and its receipt becomes visible by atomic rename.
    publication_identity=$(metadata stat -c '%d:%i' -- .) || die 'cannot identify pending generation'
    bounded mv -nT -- "$work/generation" "$target/$stamp" || die 'failed to publish backup'
    [[ ! -e $work/generation ]] || die 'backup timestamp already exists'
    bounded sync -- "$target" || die 'failed to sync the backup directory'
    bounded mv -nT -- .pending-receipt receipt.json && [[ ! -e .pending-receipt ]] ||
        die 'failed to publish the verified receipt'
    bounded sync -- . || die 'failed to sync the verified receipt'
    publication_identity=''
    printf '%s\n' "$stamp" 'verified_partial'
    stat -c '%n %s bytes' -- "${files[@]}" SHA256SUMS receipt.json
}

# Wait for the disposable server over its private loopback.
wait_for_postgres() {
    local disposable=$1 ready_deadline=$((SECONDS + 60))
    while (( SECONDS < ready_deadline && SECONDS < deadline - CLEANUP_RESERVE )); do
        if run_timed 3 docker exec "$disposable" pg_isready -h 127.0.0.1 -U postgres -d postgres >/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}

verify_dump() {
    local file=$1 image=$2 major=$3 expected actual expected_posts actual_posts disposable runtime
    local archive=$RESTORE_DATA/backup.dump listing=$work/scratch/result scratch uid=$EUID gid account_file
    scratch="$work/scratch/${file%.dump}"
    gid=$(metadata id -g) || die 'cannot determine restore group'
    if (( uid == 0 )); then uid=65532 gid=65532; fi
    mkdir -m 700 -- "$scratch" "$scratch/data"
    check_same_mount "$scratch/data" || die 'SQL scratch must stay on the encrypted mount'
    for account_file in "$scratch/passwd" "$scratch/group" "$scratch/data/backup.dump"; do
        install -m 600 -- /dev/null "$account_file"
    done
    # Give initdb a local account for the numeric UID so the encrypted
    # work tree remains removable by its host owner. No host accounts are read.
    printf 'root:x:0:0:root:/root:/bin/sh\nrestore:x:%s:%s:restore:%s:/bin/sh\n' \
        "$uid" "$gid" "$RESTORE_DATA" > "$scratch/passwd"
    if (( gid == 0 )); then
        printf 'root:x:0:\n' > "$scratch/group"
    else
        printf 'root:x:0:\nrestore:x:%s:\n' "$gid" > "$scratch/group"
    fi
    if (( EUID == 0 )); then
        chown -- "$uid:$gid" "$scratch/passwd" "$scratch/group" "$scratch/data" "$scratch/data/backup.dump"
    fi
    disposable="cf-postiz-restore-$job_id-${file%.dump}"
    runtime=$((deadline - SECONDS - CLEANUP_RESERVE - 5))
    (( runtime > 0 )) || die 'no time left for SQL restore'
    # Bind over the image's VOLUME so PostgreSQL, the staged dump, and its
    # temporary files all use the encrypted mount.
    bounded "${ISOLATED_RUN[@]}" --detach --name "$disposable" --label "$JOB_LABEL=$job_id" \
        --ipc none --user "$uid:$gid" \
        --mount "type=bind,source=$scratch/data,target=$RESTORE_DATA,bind-recursive=disabled" \
        --mount "type=bind,source=$scratch/passwd,target=/etc/passwd,readonly,bind-recursive=disabled" \
        --mount "type=bind,source=$scratch/group,target=/etc/group,readonly,bind-recursive=disabled" \
        -e "HOME=$RESTORE_DATA" -e "TMPDIR=$RESTORE_DATA" \
        --entrypoint timeout "$image" -k 2 "$runtime" sh -ec "$RESTORE_SESSION" sh "$RESTORE_DATA" >/dev/null ||
        die "could not start restore container for $file"
    wait_for_postgres "$disposable" || die "restore database not ready for $file"
    bounded docker exec "$disposable" createdb -h 127.0.0.1 -U postgres restore_check ||
        die "could not create restore database for $file"
    # shellcheck disable=SC2016
    bounded docker exec -i "$disposable" sh -ec 'umask 077; cat > "$1"' sh "$archive" < "$file" ||
        die "could not stage $file in restore container"

    bounded docker exec "$disposable" pg_restore --list "$archive" > "$listing" ||
        die "could not read archive listing for $file"
    expected=$(awk -v major="$major" -v file="$file" '
        /^;[[:space:]]+Dumped from database version:/ {
            sub(/^;[[:space:]]+Dumped from database version:[[:space:]]*/, "")
            split($0, version, /[^0-9]/)
            matching_version += (version[1] == major)
        }
        /^[0-9]+;/ && (($4 == "TABLE" && $5 != "DATA" && $5 != "ATTACH") ||
                      ($4 == "FOREIGN" && $5 == "TABLE")) { tables++ }
        /^[0-9]+;/ && $4 == "TABLE" && $5 == "DATA" && $6 == "public" && $7 == "Post" { post_data++ }
        END {
            if (matching_version != 1 || tables == 0 || (file == "postiz.dump" && post_data != 1)) exit 1
            print tables
        }' "$listing") || die "invalid archive listing or empty schema for $file"

    if [[ $file == postiz.dump ]]; then
        # The TOC has no row counts. Text COPY escapes newlines within fields,
        # so each physical line in the archived COPY block is one stored row.
        # The whole pipeline is timed and its process group can be cancelled.
        local copy_awk='
            /^COPY public\."Post" \(.*\) FROM stdin;$/ && !in_copy { in_copy=1; blocks++; next }
            in_copy && $0 == "\\." { in_copy=0; next }
            in_copy { rows++ }
            END { if (in_copy || blocks != 1) exit 1; print rows + 0 }
        '
        # shellcheck disable=SC2016
        bounded bash -o pipefail -c 'docker exec "$1" pg_restore --data-only --schema=public --table=Post --file=- "$2" |
            awk "$3"' bash "$disposable" "$archive" "$copy_awk" > "$listing" ||
            die "could not count archived Post rows in $file"
        read -r expected_posts < "$listing"
    fi

    bounded docker exec "$disposable" pg_restore --exit-on-error --single-transaction --no-owner --no-acl \
        --no-tablespaces -h 127.0.0.1 -U postgres -d restore_check "$archive" >/dev/null ||
        die "restore failed for $file"
    local query=(docker exec "$disposable" psql -X -w -h 127.0.0.1 -U postgres -d restore_check -At -v ON_ERROR_STOP=1 -c)
    bounded "${query[@]}" "$TABLE_COUNT" > "$listing" || die "could not count restored tables in $file"
    read -r actual < "$listing" || die "invalid restored table count in $file"
    [[ $actual =~ ^[0-9]+$ ]] || die "invalid restored table count in $file"
    [[ $actual == "$expected" ]] || die "$file tables: got $actual, expected $expected"
    if [[ $file == postiz.dump ]]; then
        bounded "${query[@]}" 'SELECT count(*) FROM public."Post"' > "$listing" ||
            die "could not count restored Post rows in $file"
        read -r actual_posts < "$listing" || die "invalid restored Post row count in $file"
        [[ $actual_posts =~ ^[0-9]+$ ]] || die "invalid restored Post row count in $file"
        [[ $actual_posts == "$expected_posts" ]] || die "$file Post rows: got $actual_posts, expected $expected_posts"
    fi
    remove_job_containers "$job_id" metadata "$disposable" || die "restore container cleanup failed for $file"
    bounded rm -rf --one-file-system -- "$scratch" || die "restore scratch cleanup failed for $file"
    if [[ $mode == verify ]]; then
        printf '%s %s tables\n' "$file" "$actual"
        if [[ $file == postiz.dump ]]; then printf '%s %s Post rows\n' "$file" "$actual_posts"; fi
    fi
}

verify_components() {
    local docker_root started
    disk_check "$work"
    docker_root=$(metadata docker info --format '{{.DockerRootDir}}') || die 'cannot locate Docker storage'
    [[ $docker_root == /* && -d $docker_root ]] || die 'invalid Docker storage path'
    disk_check "$docker_root"

    started=$(capture_time)
    verify_dump postiz.dump "$POSTIZ_IMAGE" 17
    record_interval postiz_sql verification "$started"

    disk_check "$work"
    started=$(capture_time)
    verify_dump temporal-temporal.dump "$TEMPORAL_IMAGE" 16
    record_interval temporal_history verification "$started"

    disk_check "$work"
    started=$(capture_time)
    bounded python3 "$helper" verify-uploads uploads.tar "$work/scratch" || die 'uploads archive or safe restore check failed'
    record_interval postiz_uploads verification "$started"
    bounded rm -rf --one-file-system -- "$work/scratch/uploads" || die 'uploads restore cleanup failed'

    if [[ -e factory.sqlite3 ]]; then
        disk_check "$work"
        started=$(capture_time)
        bounded env "TMPDIR=$work/scratch" python3 "$helper" verify-sqlite factory.sqlite3 "$work/scratch" ||
            die 'factory SQLite restore integrity check failed'
        record_interval factory_sqlite verification "$started"
        bounded rm -f -- "$work/scratch/factory-restored.sqlite3" || die 'SQLite restore cleanup failed'
    fi
}

check_generation() {
    private_file SHA256SUMS && private_file receipt.json &&
        check_same_mount SHA256SUMS && check_same_mount receipt.json ||
        die 'SHA256SUMS or receipt.json missing or invalid'
    # shellcheck disable=SC2016
    bounded bash -o pipefail -c 'sha256sum -- "$@" | cmp -s -- SHA256SUMS -' bash "${files[@]}" receipt.json ||
        die 'SHA256SUMS mismatch'
    bounded python3 "$helper" check-receipt . "$1" "${files[@]}" || die 'invalid partial backup receipt'
}

verify_backup() {
    local parent=${target%/*}
    lock_target "$parent"
    private_dir "$target" && check_same_mount "$target" || die 'backup generation must be private and on /secure'
    [[ ${target##*/} =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || die 'invalid generation directory name'
    cd -- "$target"
    backup_files
    check_generation "${target##*/}"
    prepare_work "$parent"
    verify_components
    refresh_cutoff
    printf '%s\n' 'verified_partial'
}

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
helper=$repo/ops/postiz_backup_checks.py
export PYTHONPATH="$repo/src"
tenant_setting=${CF_TENANTS_ROOT-tenants}
[[ -n $tenant_setting && $tenant_setting != *$'\n'* ]] || die 'Shabbat check failed: invalid factory tenant root' 10
if [[ $tenant_setting != /* ]]; then tenant_setting=$PWD/$tenant_setting; fi
tenant_root=$(metadata realpath -e -- "$tenant_setting") &&
    [[ -d $tenant_root ]] &&
    tenant_identity=$(metadata stat -Lc '%d:%i' -- "$tenant_root") ||
    die 'Shabbat check failed: factory tenant root is missing or invalid' 10
now=$(metadata date +%s) || die 'cannot determine the time'
[[ $now =~ ^[0-9]+$ ]] || die 'cannot determine the time'
cutoff=$((now + BUDGET))
guard "$now" "$cutoff"

[[ $target == /* && $target != *[\",]* && $target != *$'\n'* ]] || die 'use an absolute canonical backup path'
canonical=$(metadata realpath -m -- "$target") || die 'cannot resolve backup path'
[[ $canonical == "$target" && $target != / && $target != /secure &&
   $target != /opt/postiz && $target != /opt/postiz/* ]] || die 'invalid or noncanonical backup path'
disk_path=$target
while [[ ! -e $disk_path ]]; do disk_path=${disk_path%/*}; disk_path=${disk_path:-/}; done
[[ -d $disk_path ]] || die 'backup path must be a directory'
secure_mount "$disk_path"
disk_check "$disk_path"

if [[ -n $factory_sqlite ]]; then
    [[ $factory_sqlite == /* && $factory_sqlite != *$'\n'* &&
       ${factory_sqlite,,} != *shadow* && $factory_sqlite != "$target" && $factory_sqlite != "$target/"* ]] ||
        die 'select an absolute durable factory SQLite path outside backup and shadow paths'
    check_factory_source
fi

shopt -s nullglob
stamp=$(metadata date -u -d "@$now" +%Y%m%dT%H%M%SZ)
case "$mode" in
    dry) preview_backup ;;
    verify) verify_backup ;;
    apply) create_backup ;;
esac
