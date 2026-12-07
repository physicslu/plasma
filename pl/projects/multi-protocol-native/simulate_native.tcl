# V1-V3 native IP behavioral simulation (verification only).
# Reuses the production create_project.tcl / create_block_design.tcl verbatim:
# same IP VLNVs, parameters, clocks, resets, fabric, IRQ map and PLASMA RTL.
# Vivado substitutes the AMD Zynq-7000 VIP for processing_system7 in
# behavioral simulation; the testbench drives M_AXI_GP0 through its API.
# Testbench and peer models are added ONLY to the sim_1 fileset.
set here [file dirname [file normalize [info script]]]
foreach var {PLASMA_SIM_SUITE} {
    if {![info exists ::env($var)]} {error "SIM_ENV_MISSING:$var"}
}
if {$::env(PLASMA_SIM_SUITE) ni {v1 v2 v3 all}} {error "SIM_SUITE_INVALID"}
source [file join $here create_project.tcl]
set sim_sources [list [file join $pl verification models native_protocol_peers.sv] \
                     [file join $pl sim multi_protocol_native_tb.sv]]
foreach f [get_files -of_objects [get_filesets sources_1]] {
    if {[string match "$pl/sim/*" $f] || [string match "$pl/verification/*" $f]} {
        error "SIM_SOURCE_IN_SYNTHESIS_SET:$f"
    }
}
add_files -fileset sim_1 -norecurse $sim_sources
set_property file_type SystemVerilog [get_files $sim_sources]
set n [dict get $cfg SITE_COUNT]
set defines [list PLASMA_SITES=$n PLASMA_MASK=[expr {[dict get $cfg ENABLE_SWD] | ([dict get $cfg ENABLE_UART] << 1) | ([dict get $cfg ENABLE_SPI] << 2) | ([dict get $cfg ENABLE_IIC] << 3)}]]
if {$n >= 2} {lappend defines PLASMA_SITE2}
if {$n >= 4} {lappend defines PLASMA_SITE4}
set_property verilog_define $defines [get_filesets sim_1]
set_property top multi_protocol_native_tb [get_filesets sim_1]
set_property top_lib xil_defaultlib [get_filesets sim_1]
set_property -name {xsim.simulate.runtime} -value {all} -objects [get_filesets sim_1]
set_property -name {xsim.simulate.log_all_signals} -value {false} -objects [get_filesets sim_1]
set_property -name {xsim.elaborate.debug_level} -value {off} -objects [get_filesets sim_1]
set_property -name {xsim.simulate.xsim.more_options} -value "-testplusarg SUITE=$::env(PLASMA_SIM_SUITE)" -objects [get_filesets sim_1]
update_compile_order -fileset sim_1
# Exact native IP inventory with the behavior-relevant generated parameters.
foreach cell [lsort [get_bd_cells -hierarchical -filter {TYPE == ip}]] {
    set vlnv [get_property VLNV $cell]
    if {[regexp {axi_uart16550|axi_quad_spi|axi_iic|axi_intc|clk_wiz|proc_sys_reset|processing_system7} $vlnv]} {
        set keys {}
        foreach k {C_SCK_RATIO Multiples16 Async_Clk C_FIFO_DEPTH C_EXTERNAL_XIN_CLK_HZ_d IIC_FREQ_KHZ C_SCL_INERTIAL_DELAY C_SDA_INERTIAL_DELAY AXI_ACLK_FREQ_MHZ C_NUM_INTR_INPUTS C_KIND_OF_INTR C_IRQ_IS_LEVEL C_AUX_RESET_HIGH CLKOUT1_REQUESTED_OUT_FREQ CLKOUT2_REQUESTED_OUT_FREQ} {
            set val [get_property -quiet CONFIG.$k $cell]
            if {$val ne ""} {lappend keys $k=$val}
        }
        puts "MULTI_SIM_IP [get_property NAME $cell] $vlnv [join $keys ,]"
    }
}
puts "MULTI_SIM_DEFINES $defines"
launch_simulation -simset sim_1 -mode behavioral
close_sim -quiet
puts "MULTI_SIM_LAUNCH_COMPLETE"
