#!/bin/bash
# Tapis entry point: transcribe every recording in the "recordings" input folder.
# App arguments (positional): batch size, time budget in minutes (0 = none), language code or "auto".
# No access token is taken or printed: speaker labels (diarization) are not produced.
set -euo pipefail
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True

batch_size="${1:-8}"
time_budget_min="${2:-0}"
language="${3:-en}"

in_dir="${_tapisExecSystemInputDir}/recordings"
prev_dir="${_tapisExecSystemInputDir}/previous"
out_dir="${_tapisExecSystemOutputDir}"

extra=()
if [ -e "${prev_dir}" ]; then extra+=(--previous "${prev_dir}"); fi

exec python /tapis/transcribe.py --input "${in_dir}" --output "${out_dir}" \
  --batch-size "${batch_size}" --time-budget-min "${time_budget_min}" --language "${language}" \
  "${extra[@]}"
