#!/bin/sh
# Example check script for a VM that runs Docker containers. It is run by /bin/sh as root inside the copy, through
# the QEMU guest agent, and with compare_with_live also inside the live VM. IT MUST ONLY READ.
#
# $1 is "copy" or "live". Only lines of the form name=number are used:
#   ok_X=1                         X is fine, any other number is a failure
#   X_running=2, X_expected=3      a failure if fewer are running than expected
#   count_X=1234                   a failure if 0, if -1 (could not be queried) or if far from the live VM's number
#   oom_kills, memory_pressure     tell a copy with too little memory from a broken backup
#   end=1                          has to be the last line, otherwise the script counts as aborted
# The checks are repeated for up to 8 minutes until everything is fine, so services have time to start.
export LC_ALL=C

number() { case "$2" in ''|*[!0-9]*) echo "$1=-1" ;; *) echo "$1=$2" ;; esac; }

number ok_root_writable "$(awk '$2 == "/" { split($4, a, ","); print (a[1] == "rw") ? 1 : 0; exit }' /proc/mounts)"
number oom_kills "$(awk '$1 == "oom_kill" { print $2 }' /proc/vmstat)"
number memory_pressure "$(awk '$1 == "some" { sub("avg300=", "", $4); print int($4) }' /proc/pressure/memory 2>/dev/null)"

# Every container with a restart policy should be running.
expected=0
running=0
if ids=$(docker ps -aq 2>/dev/null); then
  echo ok_docker=1
  for id in $ids; do
    state=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}} {{.State.Running}}' "$id" 2>/dev/null)
    case "$state" in
      no\ *|\ *|'') ;;
      *\ true) expected=$((expected + 1)); running=$((running + 1)) ;;
      *) expected=$((expected + 1)) ;;
    esac
  done
else
  echo ok_docker=0
fi
echo "containers_expected=$expected"
echo "containers_running=$running"

# Example: number of rows in a PostgreSQL table, in a read-only session.
# rows=$(docker exec app-db-1 sh -c 'PGOPTIONS="-c default_transaction_read_only=on" \
#        psql -X -q -At -U "$POSTGRES_USER" -c "select count(*) from documents"' 2>/dev/null)
# number count_documents "$rows"

echo end=1
