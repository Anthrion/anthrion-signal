"""Run a Python workflow step and report its elapsed time and Linux peak RSS."""
import subprocess
import sys
from time import monotonic


def main():
    started = monotonic()
    result = subprocess.run([sys.executable, *sys.argv[1:]], check=False)
    elapsed = monotonic() - started
    if sys.platform == "linux":
        import resource

        peak_kib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        print(f"Peak process memory {peak_kib:,} KiB, elapsed {elapsed:.1f} seconds", flush=True)
    else:
        print(f"Elapsed {elapsed:.1f} seconds", flush=True)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    sys.exit(main())
