"""Sample host CPU, memory and accessible CoreX devices for BenchForge."""
import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import time


def sample():
    proc = subprocess.run(
        ["/usr/local/corex/bin/ixsmi", "--query-gpu=index,memory.used,utilization.gpu",
         "--format=csv,noheader,nounits"],
        capture_output=True, check=True, text=True, timeout=8,
    )
    cards, unavailable = [], []
    for index, mem, utilization in csv.reader(proc.stdout.splitlines(), skipinitialspace=True):
        if mem == "[N/A]" or utilization == "[N/A]":
            unavailable.append(int(index))
        else:
            cards.append([int(index), int(mem), int(utilization)])
    cpu = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
    memory = next(row for row in Path("/proc/meminfo").read_text().splitlines() if row.startswith("MemAvailable:"))
    return {"cards": cards, "unavailable": unavailable, "cpu": list(map(int, cpu)), "available_kib": int(memory.split()[1])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    while True:
        try:
            row = {"t": time.time(), **sample()}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if args.output is None:
                raise
            row = {"t": time.time(), "error": str(exc)}
        if args.output is None:
            print(json.dumps(row))
            return
        # The deployment selects an existing telemetry stream. Reopen for rotation.
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_APPEND), "a") as out:
            print(json.dumps(row), file=out)
        time.sleep(5)


if __name__ == "__main__":
    main()
