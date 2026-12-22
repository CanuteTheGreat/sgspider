#!/bin/sh
# Loop around "sgspider.py --backfill" for the OpenRC service (supervise-daemon restarts this script if it dies).
# Terminal conditions leave a marker file (.sgspider.backfill.<auth_failure|quota>; .complete is informational) and the loop idles until
# the marker is removed, so an auth failure / full disk is not retried in a tight loop. Exit codes: see sgbackfill.py.
cd /home/canutethegreat/sgspider || exit 1
PY=/home/canutethegreat/virtual_python/sgspider/bin/python3
while :; do
	for m in auth_failure quota; do
		if [ -e ".sgspider.backfill.$m" ]; then sleep 600; continue 2; fi
	done
	echo "=== $(date '+%F %T %Z') backfill start ==="
	$PY -u sgbackfill.py --backfill
	rc=$?
	echo "=== $(date '+%F %T %Z') backfill exited rc=$rc ==="
	case $rc in
		0) sleep 21600 ;;       # everything verified and nothing waiting: look again in 6 h (the daily run may queue a retry)
		7) sleep 3600 ;;        # albums wait for a retry round (gaps / daily / weekly): look again in an hour
		4|5) sleep 60 ;;        # marker written by the program; the loop head idles on it
		6) sleep 1800 ;;        # site trouble: back off half an hour
		*) sleep 120 ;;         # crash / unexpected: retry (resumes from the sqlite index)
	esac
done
