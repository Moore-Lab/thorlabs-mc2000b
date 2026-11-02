"""Put the repo root on sys.path so ``mc2000b`` imports when pytest runs.

pytest adds the *test* directory to sys.path, not the project root, so without
this ``import mc2000b`` fails when the suite is run from anywhere.

Nothing here touches hardware. Tests that do are in test_hardware.py and run
only when MC2000B_PORT names the chopper's port (see that file).
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
