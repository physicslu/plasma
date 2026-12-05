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
    set clk_xdc [file join $here spi_clocks.xdc]
    add_files -fileset constrs_1 -norecurse $clk_xdc
    set_property USED_IN_SYNTHESIS false [get_files $clk_xdc]
}
set_property file_type SystemVerilog [get_files -of_objects [get_filesets sources_1] *.sv]
set xdc [file join $build_dir board.xdc]
plasma_board::write_xdc $target [dict get $cfg SITE_COUNT] $xdc
add_files -fileset constrs_1 -norecurse $xdc
source [file join $here create_block_design.tcl]
