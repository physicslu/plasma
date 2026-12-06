# Reproducible common source, distinct target/config build directories.
set here [file dirname [file normalize [info script]]]
set pl [file normalize [file join $here ../..]]
source [file join $here create_native_site.tcl]
source [file join $here board_profiles.tcl]
foreach var {PLASMA_TARGET PLASMA_SITE_COUNT PLASMA_ENABLE_SWD PLASMA_ENABLE_UART PLASMA_ENABLE_SPI PLASMA_ENABLE_IIC PLASMA_BUILD_DIR PLASMA_SOURCE_SHA PLASMA_IMAGE_ID} {
    if {![info exists ::env($var)]} {error "BUILD_ENV_MISSING:$var"}
}
if {![regexp {^[a-f0-9]{40}$} $::env(PLASMA_SOURCE_SHA)] || ![regexp {^[a-f0-9]{32}$} $::env(PLASMA_IMAGE_ID)]} {error "BUILD_ID_INVALID"}
set target $::env(PLASMA_TARGET)
set board [plasma_board::profile $target]
set cfg [plasma_native::config $::env(PLASMA_SITE_COUNT) $::env(PLASMA_ENABLE_SWD) $::env(PLASMA_ENABLE_UART) $::env(PLASMA_ENABLE_SPI) $::env(PLASMA_ENABLE_IIC)]
set build_dir [file normalize $::env(PLASMA_BUILD_DIR)]
if {$target eq "pynq-z2"} {
    if {![info exists ::env(PLASMA_BOARD_REPO)] || ![file isdirectory $::env(PLASMA_BOARD_REPO)]} {error "BOARD_REPO_REQUIRED"}
    set_param board.repoPaths [list $::env(PLASMA_BOARD_REPO)]
}
create_project plasma_multi [file join $build_dir project] -part [dict get $board part]
if {$target eq "pynq-z2"} {
    set_property board_part [dict get $board board_part] [current_project]
}
foreach path {rtl/bus/opp_common_axi_lite_v1.sv rtl/bus/pl_mmio_loopback_axi_lite.sv rtl/site/site_pin_mux.sv rtl/site/site_pin_axi.sv rtl/site/site_pin_axi_bd.sv rtl/site/site_native_signals.sv rtl/site/site_pad_guard.sv} {
    add_files -norecurse [file join $pl $path]
}
if {[plasma_native::enabled $cfg swd]} {
    foreach path {rtl/swd/plasma_swd_transaction_engine.sv rtl/swd/plasma_swd_site_axi_lite.sv} {
        add_files -norecurse [file join $pl $path]
    }
}
if {[plasma_native::enabled $cfg spi]} {
    foreach path {rtl/site/spi_clock_divider.sv rtl/site/spi_clock_divider_axi.sv rtl/site/spi_clock_bus_guard.sv} {
        add_files -norecurse [file join $pl $path]
    }
    # Worst-case N=1, 50 MHz local clocks. Constrain the actual BUFG
    # output relative to the 100 MHz divider flop clock, not a virtual clock.
    set clk_xdc [file join $build_dir spi_clocks.xdc]
    set f [open $clk_xdc w]
    for {set s 1} {$s <= [dict get $cfg SITE_COUNT]} {incr s} {
        puts $f [format {create_generated_clock -name spi_site%d_fastest -source [get_pins -hierarchical -filter {NAME =~ *clkdiv_site%d*ref_clk_o_reg/C}] -divide_by 2 [get_pins -hierarchical -filter {NAME =~ *clkdiv_site%d*clk_buffer/O}]} $s $s $s]
    }
    close $f
    add_files -fileset constrs_1 -norecurse $clk_xdc
    set_property USED_IN_SYNTHESIS false [get_files $clk_xdc]
    set_property PROCESSING_ORDER LATE [get_files $clk_xdc]
    # Native SPI connects to the programmable Pin Router, not directly to
    # an IOB. Correct only the two exact IP register placement properties
    # identified by routed PLIO-6/REQP-1617 reports; no timing or DRC waiver.
    set iob_xdc [file join $build_dir spi_router_iob.xdc]
    set f [open $iob_xdc w]
    for {set s 1} {$s <= [dict get $cfg SITE_COUNT]} {incr s} {
        foreach suffix {
            NO_DUAL_QUAD_MODE.QSPI_NORMAL/IO1_I_REG
            NO_DUAL_QUAD_MODE.QSPI_NORMAL/QSPI_LEGACY_MD_GEN.QSPI_CORE_INTERFACE_I/LOGIC_FOR_MD_0_GEN.SPI_MODULE_I/RATIO_NOT_EQUAL_4_GENERATE.SCK_O_NQ_4_NO_STARTUP_USED.SCK_O_NE_4_FDRE_INST
        } {
            set name system_i/spi_site${s}/U0/$suffix
            puts $f [format {set spi_internal_reg [get_cells -hierarchical -filter {NAME == %s}]} $name]
            puts $f {set_property IOB FALSE $spi_internal_reg}
        }
    }
    close $f
    add_files -fileset constrs_1 -norecurse $iob_xdc
    set_property USED_IN_SYNTHESIS false [get_files $iob_xdc]
    set_property PROCESSING_ORDER LATE [get_files $iob_xdc]
    # Cardinality/property validation belongs in ordinary Vivado Tcl, not XDC.
    # The implementation driver checks each exact named register after routing.
}
set_property file_type SystemVerilog [get_files -of_objects [get_filesets sources_1] *.sv]
set xdc [file join $build_dir board.xdc]
plasma_board::write_xdc $target [dict get $cfg SITE_COUNT] $xdc
add_files -fileset constrs_1 -norecurse $xdc
source [file join $here create_block_design.tcl]
