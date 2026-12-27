#!/bin/sh
# notice.sh FIRST DETAIL LOG SIGN: one wording of "a backup failed".
fact="The nightly backup did not finish: the disk was full."
act="Free 12 GB on the backup disk before 02:00."
log="Last lines of its log:
  01:12  copying photos/2024
  01:13  no space left on device"
[ "$3" = link ] && log="Its log: backup-log://tonight"
[ "$4" = marked ] && printf '[needs you] '
[ "$1" = fact ] && printf '%s' "$fact" || printf '%s' "$act"
[ "$2" = none ] && exit 0
[ "$1" = fact ] && printf '\n%s' "$act" || printf '\n%s' "$fact"
[ "$2" = full ] && printf '\n\n%s' "$log"
exit 0
