# Candidate physical routing from checked-in PYNQ-Z2 master XDC and vendor
# Microphase Z7-LITE R11 reference manual JP1/JP2 tables, not physical HIL.
# 12 data + permit/fault per Site. Never attach a DUT without the DIB guard.
namespace eval plasma_board {
    proc profile {target} {
        switch -- $target {
            pynq-z2 {
                # JA/JB first two pins preserve the legacy physical SWD pair.
                return [dict create part xc7z020clg400-1 crystal 50 board_part tul.com.tw:pynq-z2:part0:1.0 \
                    pins [list \
                      {Y18 Y19 Y16 Y17 U18 U19 W18 W19 T14 U12 U13 V13 V15 T15} \
                      {W14 Y14 T11 T10 V16 W16 V12 W13 R16 U17 V17 V18 T16 R17} \
                      {P18 N17 W15 T12 H15 F16 P16 P15 F19 V10 V8 W10 B20 W8} \
                      {V6 Y6 B19 U7 C20 Y8 A20 Y9 U8 W6 Y7 F20 W9 Y11}]]
            }
            z7-lite {
                # Owner-approved R11 symmetric: Sites 1/2 JP1, Sites 3/4 JP2.
                # Each header uses pins 1..10,13..28,31..32; power/GND excluded.
                # JP1 39/40 (T12/U12) excluded; see board-pin-mapping.md.
                return [dict create part xc7z010clg400-1 crystal 33.333333 board_part {} \
                    pins [list \
                      {N17 P18 R16 R17 T16 U17 W18 W19 Y18 Y19 Y16 Y17 V17 V18} \
                      {W14 Y14 V16 W16 T17 R18 V12 W13 T14 T15 T11 T10 V15 W15} \
                      {L16 L17 H15 G15 F16 F17 E18 E19 B19 A20 D19 D20 E17 D18} \
                      {H16 H17 G19 G20 J18 H18 K16 J16 C20 B20 G17 G18 L19 L20}]]
            }
            default {error "BOARD_TARGET_UNSUPPORTED"}
        }
    }
    proc write_xdc {target n path} {
        set rows [dict get [profile $target] pins]
        if {$n ni {1 2 4}} {error "SITE_COUNT_UNSUPPORTED"}
        set used {}
        set f [open $path w]
        try {
            for {set s 1} {$s <= $n} {incr s} {
                set row [lindex $rows [expr {$s-1}]]
                if {[llength $row] != 14} {error "BOARD_PIN_COUNT_INVALID"}
                for {set p 0} {$p < 14} {incr p} {
                    set pin [lindex $row $p]
                    if {$pin in $used} {error "BOARD_PIN_DUPLICATE:$pin"}
                    lappend used $pin
                    if {$p < 12} {
                        set port [format {site%d_pads[%d]} $s $p]
                        set extra ""
                    } elseif {$p == 12} {
                        set port site${s}_permit
                        set extra " PULLDOWN TRUE"
                    } else {
                        set port site${s}_fault
                        set extra " PULLUP TRUE"
                    }
                    puts $f [format {set_property -dict {PACKAGE_PIN %s IOSTANDARD LVCMOS33%s} [get_ports {%s}]} $pin $extra $port]
                }
            }
        } finally {close $f}
        return $used
    }
}
