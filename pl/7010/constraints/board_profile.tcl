# XC7Z010 platform (pl/7010/, M2-DR-01): Microphase Z7-LITE R11 board profile.
# Candidate physical routing from the vendor Microphase Z7-LITE R11 reference
# manual JP1/JP2 tables, not physical HIL. No checked-in XDC exists for this
# platform; Site pin constraints are generated from this profile.
# 12 data pins per Site. IP-2E: no external permit/fault pins; the pad guard
# inputs are internal constants (development profile, no external fault sense).
# Owner-approved R11 symmetric: Sites 1/2 JP1, Sites 3/4 JP2.
# Each header uses pins 1..10,13..14,17..28; power/GND excluded.
# JP1 39/40 (T12/U12) excluded; see pl/projects/multi-protocol-native/board-pin-mapping.md.
# Sourced by pl/projects/multi-protocol-native/board_profiles.tcl; the result of
# this file is the profile dictionary.
dict create part xc7z010clg400-1 crystal 33.333333 board_part {} \
    pins [list \
      {N17 P18 R16 R17 T16 U17 W18 W19 Y18 Y19 Y16 Y17} \
      {W14 Y14 V16 W16 T17 R18 V12 W13 T14 T15 T11 T10} \
      {L16 L17 H15 G15 F16 F17 E18 E19 B19 A20 D19 D20} \
      {H16 H17 G19 G20 J18 H18 K16 J16 C20 B20 G17 G18}]
