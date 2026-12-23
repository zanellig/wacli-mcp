"""Run a command and stop it when standard input closes: `python until_stdin_closes.py <command> [<argument> ...]`.

The process that starts this keeps the other end of the pipe. The operating system closes that end however the
process ends, so the command can't outlive it, even when it is killed and gets no chance to clean up.

It is started by its path and imports only the standard library, so it starts fast.
"""

import os
import subprocess
import sys
import threading

_STDIN = 0
_GRACE_SECONDS = 3


def main() -> int:
    command = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)

    def stop_when_stdin_closes() -> None:
        # Not `sys.stdin`: the interpreter can't exit cleanly while a thread is blocked reading it.
        while os.read(_STDIN, 1024):
            pass
        command.terminate()
        try:
            command.wait(_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            command.kill()

    threading.Thread(target=stop_when_stdin_closes, daemon=True).start()
    return command.wait()


if __name__ == "__main__":
    sys.exit(main())
