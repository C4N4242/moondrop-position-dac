import sys

# These tests fake Linux hidraw nodes with fcntl/os-level syscalls.
collect_ignore = ["test_stage2_drivers.py"] if sys.platform == "win32" else []
