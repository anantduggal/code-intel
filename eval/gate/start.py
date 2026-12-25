"""Runs a command and writes down what it took: ``python start.py USED.json COMMAND ..``. A program on Linux begins with the largest memory that the process
which started it ever had, and :mod:`side` holds the whole record of the other side; this one is small."""

import json
import os
import subprocess
import sys

running = subprocess.Popen(sys.argv[2:])
_, status, used = os.wait4(running.pid, 0)
code = running.returncode = os.waitstatus_to_exitcode(status)
with open(sys.argv[1], "w") as out:
    json.dump({"code": code, "cpu": used.ru_utime + used.ru_stime, "maxrss": used.ru_maxrss}, out)
