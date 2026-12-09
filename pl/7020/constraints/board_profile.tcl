# XC7Z020 platform (pl/7020/, M2-DR-01): PYNQ-Z2 board profile.
# Candidate physical routing from the checked-in PYNQ-Z2 master XDC
# (pl/7020/constraints/pynq-z2-base.xdc), not physical HIL.
# 12 data pins per Site. IP-2E: no external permit/fault pins; the pad guard
# inputs are internal constants (development profile, no external fault sense).
# JA/JB first two pins preserve the legacy physical SWD pair.
# Sourced by pl/projects/multi-protocol-native/board_profiles.tcl; the result of
# this file is the profile dictionary.
dict create part xc7z020clg400-1 crystal 50 board_part tul.com.tw:pynq-z2:part0:1.0 \
    pins [list \
      {Y18 Y19 Y16 Y17 U18 U19 W18 W19 T14 U12 U13 V13} \
      {W14 Y14 T11 T10 V16 W16 V12 W13 R16 U17 V17 V18} \
      {P18 N17 W15 T12 H15 F16 P16 P15 F19 V10 V8 W10} \
      {V6 Y6 B19 U7 C20 Y8 A20 Y9 U8 W6 Y7 F20}]
