#!/usr/bin/env python3
"""Start only MFA's single-file aligner instead of its all-commands CLI."""

from montreal_forced_aligner.command_line.align_one import align_one_cli


if __name__ == "__main__":
    align_one_cli()
