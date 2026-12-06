# Exercise the production planner and native cell creation with BD spies.
source [lindex $argv 0]
proc check {condition} {
    if {![uplevel 1 [list expr $condition]]} {error "CONFIG_ASSERT:$condition"}
}
proc create_bd_cell {args} {lappend ::cells [lindex $args end]}
proc set_property {args} {lappend ::props $args}
proc get_bd_cells {args} {return [lindex $args end]}
proc get_bd_pins {args} {return [lindex $args end]}
proc get_bd_intf_pins {args} {return [lindex $args end]}
proc connect_bd_net {args} {lappend ::nets $args}
proc connect_bd_intf_net {args} {lappend ::links $args}
proc get_bd_addr_segs {args} {return [lindex $args end]}
proc get_bd_addr_spaces {args} {return [lindex $args end]}
proc assign_bd_address {args} {lappend ::mapped [lindex $args 1]}
foreach n {1 2 4} {
    for {set mask 1} {$mask < 16} {incr mask} {
        set flags {}
        for {set b 0} {$b < 4} {incr b} {lappend flags [expr {($mask >> $b)&1}]}
        set cfg [plasma_native::config $n {*}$flags]
        set plan [plasma_native::plan $cfg]
        check {[dict get $plan capabilities] == ($mask | (($mask&4) ? 16 : 0))}
        check {[dict get $plan site_present] == (1 << $n)-1}
        check {[dict get $plan site_ready] == 0}
        # Independent expected layout and production wiring spy, all 45 configs.
        set expected_irq {}
        for {set slot 0} {$slot < 20} {incr slot} {
            set site [expr {$slot/5+1}]
            set offset [expr {$slot%5}]
            set kind [lindex {gpio swd uart spi iic} $offset]
            set port [lindex {irq site_irq ip2intc_irpt ip2intc_irpt iic2intc_irpt} $offset]
            if {$site <= $n && ($offset == 0 || ($mask & (1 << ($offset-1))))} {
                if {$kind eq "spi"} {lappend expected_irq spi_bus_site$site/spi_irq_sync} else {lappend expected_irq ${kind}_site$site/$port}
            } else {
                lappend expected_irq zero/dout
            }
        }
        check {[dict get $plan irq_sources] eq $expected_irq}
        set ::cells {}; set ::props {}; set ::nets {}
        plasma_native::wire_fixed_irqs $cfg
        check {$::cells eq {irq_concat}}
        check {$::props eq {{CONFIG.NUM_PORTS 20 irq_concat}}}
        check {[llength $::nets] == 20}
        for {set slot 0} {$slot < 20} {incr slot} {
            check {[lindex $::nets $slot] eq [list [lindex $expected_irq $slot] irq_concat/In$slot]}
        }
        set windows [dict get $plan windows]
        set count 0
        foreach flag $flags {incr count $flag}
        set prog [expr {($mask&4)!=0}]
        check {[llength $windows] == 3+$n*(1+$count+$prog)}
        check {[dict get $plan num_mi] == [llength $windows]}
        check {[dict get $plan root_mi] == $n+3}
        check {[dict get $plan site_mi] == $count+1+$prog}
        check {[dict get $plan root_mi] <= 16 && [dict get $plan site_mi] <= 16}
        # Site SWD master port (M01) register slice only when SWD is compiled.
        for {set site 1} {$site <= 4} {incr site} {
            check {[plasma_native::site_regslice_mi $cfg site${site}_axi] eq (($mask&1) ? {1} : {})}
        }
        check {[plasma_native::site_regslice_mi $cfg root_axi] eq {}}
        set names {}
        set ranges {}
        foreach window $windows {
            lassign $window name addr size
            lappend names $name
            check {$addr % $size == 0}
            foreach range $ranges {
                lassign $range base length
                check {$addr+$size <= $base || $base+$length <= $addr}
            }
            lappend ranges [list $addr $size]
        }
        check {[lsearch -all -exact $names common] eq "0"}
        check {[lsearch -all -exact $names lt02] eq "1"}
        set ::cells {}; set ::links {}; set ::mapped {}; set ::props {}; set ::nets {}
        for {set site 1} {$site <= $n} {incr site} {
            set masters {}
            foreach kind {swd uart spi iic} {
                set expected [plasma_native::enabled $cfg $kind]
                set name [expr {$kind eq "spi" ? "spi_bus_site$site" : "${kind}_site$site"}]
                set present [expr {$name in $names}]
                check {$expected == $present}
                if {$expected && $kind ne "swd"} {dict set masters $kind master_${kind}_$site}
            }
            if {$prog} {dict set masters clkdiv master_clkdiv_$site}
            set native [plasma_native::create $cfg $site clk reset uartclk $masters ps]
            if {$mask&4} {
                check {[list clkdiv_site$site/ref_clk spi_site$site/ext_spi_clk] in $::nets}
                check {[list clkdiv_site$site/ref_clk spi_site$site/s_axi_aclk] in $::nets}
                check {[list clkdiv_site$site/local_resetn spi_site$site/s_axi_aresetn] in $::nets}
                check {[list clk spi_site$site/s_axi_aclk] ni $::nets}
                set spi_props [lindex [lsearch -inline -index 2 $::props spi_site$site] 1]
                check {[dict get $spi_props CONFIG.C_SCK_RATIO] == 2}
                check {[dict get $spi_props CONFIG.Async_Clk] == 0}
                check {[list spi_bus_site$site/M_AXI spi_cross_site$site/S_AXI] in $::links}
                check {[list spi_cross_site$site/M_AXI spi_site$site/AXI_LITE] in $::links}
                check {[list spi_site$site/ip2intc_irpt spi_bus_site$site/spi_irq_async] in $::nets}
                check {"clkdiv_site$site" in $names}
            }
            check {[llength [dict get $native irq]] == [dict size $masters]-$prog}
        }
        set expected {}
        foreach name $names {if {[regexp {^(uart|spi_bus|clkdiv|iic)_site} $name]} {lappend expected $name}}
        if {$prog} {for {set site 1} {$site <= $n} {incr site} {lappend expected spi_site$site spi_cross_site$site}}
        check {[lsort $::cells] eq [lsort $expected]}
        check {[llength $::links] == [llength $expected]}
        check {[llength [lsort -unique $::mapped]] == [llength $expected]-2*$prog*$n}
    }
}
foreach bad {{8 1 1 1 1} {3 1 0 0 0} {0 1 0 0 0} {4 2 0 0 0} {4 0 0 0 0}} {
    check {[catch {plasma_native::config {*}$bad}]}
}
puts "45 compile configurations: Tcl plan, fixed 20-slot IRQ wiring and native cell-spy checks PASS"
