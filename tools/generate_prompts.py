#!/usr/bin/env python3
"""Generate prompts with the Northmere Instruments prompt engine.

Run from the ComfyUI-NorthmereInstruments project directory:
    python generate_100_prompts.py examples/beauty_prompt.txt
    python generate_100_prompts.py examples/beauty_prompt.txt -o prompts.txt -n 100 --seed 42 -t 8
"""

import argparse
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from northmere_instruments.dynamic_prompt_sampler import expand_prompt


def main():
    parser = argparse.ArgumentParser(
        description="Generate prompts using Northmere Instruments"
    )
    parser.add_argument("template", type=Path, help="Input prompt template (.txt)")
    parser.add_argument("-o", "--output", type=Path, default=Path("generated_prompts.txt"))
    parser.add_argument("-n", "--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=None, help="Starting seed (random if omitted)")
    parser.add_argument("-t", "--threads", type=int, default=8, help="Number of worker threads (default: 8)")
    args = parser.parse_args()

    if not 1 <= args.count <= 2**64:
        parser.error("Count must be positive and seeds must fit in unsigned 64-bit range")

    if args.threads < 1:
        parser.error("Thread count must be positive")

    if args.seed is None:
        args.seed = secrets.randbelow(2**64 - args.count + 1)

    if args.seed < 0 or args.seed + args.count > 2**64:
        parser.error("Seeds must fit in unsigned 64-bit range")

    template = args.template.read_text(encoding="utf-8")
    workers = min(args.threads, args.count)
    prompts = [None] * args.count

    def generate_prompt(i):
        return f"# Prompt {i + 1}\n{expand_prompt(template, seed=args.seed + i)}"

    start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(generate_prompt, i): i
            for i in range(args.count)
        }

        for completed, future in enumerate(as_completed(futures), 1):
            prompts[futures[future]] = future.result()

            elapsed = time.perf_counter() - start
            rate = completed / max(elapsed, 1e-9)
            eta = (args.count - completed) / rate

            print(
                f"\rProgress: {completed}/{args.count} "
                f"({completed / args.count:.1%}) | "
                f"{rate:.2f} prompts/s | "
                f"Elapsed: {elapsed:.1f}s | "
                f"ETA: {eta:.1f}s    ",
                end="",
                flush=True,
            )

    print()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(prompts) + "\n", encoding="utf-8")

    elapsed = time.perf_counter() - start
    print(
        f"Saved {len(prompts)} prompts to {args.output} "
        f"in {elapsed:.2f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()