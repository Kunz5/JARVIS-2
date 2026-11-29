"""Live: one open-ended request the AI must solve by writing and running its own script."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from check_brain import ask  # noqa: E402

if __name__ == "__main__":
    ask("Count how many files of each extension are in my Downloads folder (top level only) and tell me the top 5.",
        approve="approve", wait=150)
