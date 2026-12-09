# Shared board-profile selection for the parameterized multi-protocol build.
# Platform-specific part, reference clock, board part and Site pins live in the
# platform directories (M2-DR-01): pl/7020/constraints/board_profile.tcl
# (pynq-z2, XC7Z020) and pl/7010/constraints/board_profile.tcl (z7-lite, XC7Z010).
namespace eval plasma_board {
    variable pl_dir [file normalize [file join [file dirname [info script]] .. ..]]
    variable platforms {pynq-z2 7020 z7-lite 7010}
    proc profile {target} {
        variable pl_dir
        variable platforms
        if {![dict exists $platforms $target]} {error "BOARD_TARGET_UNSUPPORTED"}
        return [source [file join $pl_dir [dict get $platforms $target] constraints board_profile.tcl]]
    }
    proc write_xdc {target n path} {
        set rows [dict get [profile $target] pins]
        if {$n ni {1 2 4}} {error "SITE_COUNT_UNSUPPORTED"}
        set used {}
        set f [open $path w]
        try {
            for {set s 1} {$s <= $n} {incr s} {
                set row [lindex $rows [expr {$s-1}]]
                if {[llength $row] != 12} {error "BOARD_PIN_COUNT_INVALID"}
                for {set p 0} {$p < 12} {incr p} {
                    set pin [lindex $row $p]
                    if {$pin in $used} {error "BOARD_PIN_DUPLICATE:$pin"}
                    lappend used $pin
                    puts $f [format {set_property -dict {PACKAGE_PIN %s IOSTANDARD LVCMOS33} [get_ports {site%d_pads[%d]}]} $pin $s $p]
                }
            }
        } finally {close $f}
        return $used
    }
}
