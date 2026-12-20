#!/usr/bin/env bash
# Build the persistent OSRS RFLXQ8V2 native scorer (macOS ARM64, runtime-gated SME2).
#
# Reads (never edits) a saariuslystoned/reflex checkout, copies its
# reflex_decision_scorer.cpp into $OUT, applies reflex_osrs_anchor.patch (V2
# anchor-gather branch for OSRS cand_head models), and links sme2_gemm_packed.S.
#
# Usage: tools/native/build_reflex_osrs_native.sh [REFLEX_ROOT] [OUT_DIR]
#   REFLEX_ROOT default: $REFLEX_ROOT or ~/Developer/repos/saariuslystoned/reflex
#   OUT_DIR     default: ~/Developer/_machine-runs/reflex-v2/native
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REFLEX_ROOT="${1:-${REFLEX_ROOT:-$HOME/Developer/repos/saariuslystoned/reflex}}"
OUT="${2:-$HOME/Developer/_machine-runs/reflex-v2/native}"
CXX="${CXX:-clang++}"
CC_ASM="${CC_ASM:-clang}"

if [ "$(uname -s)" != "Darwin" ] || [ "$(uname -m)" != "arm64" ]; then
  echo "ERROR: macOS arm64 required (got $(uname -s)/$(uname -m))" >&2; exit 2
fi
CPP="$REFLEX_ROOT/android/app/src/main/cpp"
for f in "$CPP/reflex_decision_scorer.cpp" "$CPP/reflex_decision_scorer.h" "$REFLEX_ROOT/native/sme2_gemm_packed.S"; do
  [ -f "$f" ] || { echo "ERROR: missing $f" >&2; exit 2; }
done
mkdir -p "$OUT/src"
cp "$CPP/reflex_decision_scorer.cpp" "$OUT/src/reflex_decision_scorer.cpp"
patch --silent --forward "$OUT/src/reflex_decision_scorer.cpp" "$HERE/reflex_osrs_anchor.patch"

"$CC_ASM" -c "$REFLEX_ROOT/native/sme2_gemm_packed.S" -o "$OUT/sme2_gemm_packed.o"
"$CXX" -std=c++17 -O3 -mcpu=native -pthread -DREFLEX_APPLE_SME2 \
  -I"$REFLEX_ROOT/native" -I"$CPP" \
  "$OUT/src/reflex_decision_scorer.cpp" "$HERE/reflex_osrs_serve.cpp" "$OUT/sme2_gemm_packed.o" \
  -o "$OUT/reflex_osrs_serve"

if xcrun objdump -d --mattr=+sme,+sme2 "$OUT/reflex_osrs_serve" | grep -qi smopa; then
  echo "ok: smopa present in reflex_osrs_serve"
else
  echo "FAIL: no smopa in reflex_osrs_serve" >&2; exit 1
fi
SRC_SHA="$(git -C "$REFLEX_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
echo "{\"binary\":\"$OUT/reflex_osrs_serve\",\"reflex_root\":\"$REFLEX_ROOT\",\"reflex_head\":\"$SRC_SHA\",\"sme2_runtime\":\"$(sysctl -n hw.optional.arm.FEAT_SME2 2>/dev/null || echo 0)\"}" | tee "$OUT/build_info.json"
