"""Reject forced additions without printing private filenames in CI logs."""

import subprocess
import sys

if __name__ == "__main__":
    command = ["git", "ls-files", "--cached", "--ignored", "--exclude-per-directory=.gitignore"]
    if subprocess.check_output(command):
        sys.exit(
            "Files excluded by the repository's .gitignore are tracked. "
            f"Review them privately with `{' '.join(command)}` and remove them from the index."
        )
