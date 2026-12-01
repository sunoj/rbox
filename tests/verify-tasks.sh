# Focused and complete remote verification for the durable task CLI.
# Requires an authorized Linux box; records the tested checkout identity first.
set -eu
python3 tests/check-task-layout.py
if [ "${1:-all}" = hermetic ]; then
    python3 -m unittest discover -s tests -p 'test_task_*.py'
    exit 0
fi
test "$(uname -s)" = Linux
git rev-parse HEAD
export RBOX_REMOTE_E2E=1
if [ "${1:-all}" = focused ]; then
    python3 -m unittest discover -s tests/e2e -p remote_tasks.py
    python3 -m unittest discover -s tests/e2e -p remote_resume_ensure.py
else
    python3 -m unittest discover -s tests
    python3 -m unittest discover -s tests/e2e -p 'remote_*.py'
fi
