# Isolated native AMD clock experiment, deliberately not the product BD.
set here [file dirname [file normalize [info script]]]
set pl [file normalize [file join $here ../..]]
source [file join $here board_profiles.tcl]
set out $::env(PLASMA_BUILD_DIR)
set board [plasma_board::profile $::env(PLASMA_TARGET)]
create_project spi_clock_poc [file join $out project] -part [dict get $board part]
add_files -norecurse [list [file join $pl rtl/site/spi_clock_divider.sv] [file join $pl rtl/site/spi_clock_divider_axi.sv] [file join $pl rtl/site/spi_clock_bus_guard.sv]]
set_property file_type SystemVerilog [get_files *.sv]
create_bd_design spi_clock_poc
proc wire_poc {args} {
    set objects {}
    foreach n $args {
        if {[string first "/" $n] >= 0} {lappend objects [get_bd_pins $n]} else {lappend objects [get_bd_ports $n]}
    }
    connect_bd_net {*}$objects
}
create_bd_port -dir I -type clk clk_100m
set_property CONFIG.FREQ_HZ 100000000 [get_bd_ports clk_100m]
create_bd_port -dir I -type rst resetn
set_property CONFIG.POLARITY ACTIVE_LOW [get_bd_ports resetn]
create_bd_port -dir I quiescent
create_bd_cell -type module -reference spi_clock_divider_axi clkdiv
create_bd_cell -type module -reference spi_clock_bus_guard guard
create_bd_cell -type ip -vlnv xilinx.com:ip:axi_interconnect:2.1 fabric
set_property -dict [list CONFIG.NUM_SI 1 CONFIG.NUM_MI 2] [get_bd_cells fabric]
create_bd_cell -type ip -vlnv xilinx.com:ip:axi_clock_converter:2.1 crossing
set_property -dict [list CONFIG.PROTOCOL AXI4LITE CONFIG.ADDR_WIDTH 32 CONFIG.DATA_WIDTH 32 CONFIG.ACLK_ASYNC 1] [get_bd_cells crossing]
create_bd_cell -type ip -vlnv xilinx.com:ip:axi_quad_spi:3.2 spi
set_property -dict [list CONFIG.C_SPI_MODE 0 CONFIG.C_XIP_MODE 0 CONFIG.C_TYPE_OF_AXI4_INTERFACE 0 \
    CONFIG.C_NUM_TRANSFER_BITS 8 CONFIG.C_NUM_SS_BITS 1 CONFIG.C_USE_STARTUP 0 \
    CONFIG.C_SCK_RATIO 2 CONFIG.Async_Clk 0 CONFIG.C_FIFO_DEPTH 256] [get_bd_cells spi]
create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:aximm_rtl:1.0 S_AXI
set_property -dict [list CONFIG.PROTOCOL AXI4LITE CONFIG.ADDR_WIDTH 32 CONFIG.DATA_WIDTH 32 CONFIG.FREQ_HZ 100000000] [get_bd_intf_ports S_AXI]
set_property CONFIG.ASSOCIATED_BUSIF S_AXI [get_bd_ports clk_100m]
set_property CONFIG.ASSOCIATED_RESET resetn [get_bd_ports clk_100m]
connect_bd_intf_net [get_bd_intf_ports S_AXI] [get_bd_intf_pins fabric/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins fabric/M00_AXI] [get_bd_intf_pins clkdiv/S_AXI]
connect_bd_intf_net [get_bd_intf_pins fabric/M01_AXI] [get_bd_intf_pins guard/S_AXI]
connect_bd_intf_net [get_bd_intf_pins guard/M_AXI] [get_bd_intf_pins crossing/S_AXI]
connect_bd_intf_net [get_bd_intf_pins crossing/M_AXI] [get_bd_intf_pins spi/AXI_LITE]
wire_poc clk_100m clkdiv/s_axi_aclk fabric/ACLK fabric/S00_ACLK fabric/M00_ACLK fabric/M01_ACLK crossing/s_axi_aclk guard/aclk
wire_poc resetn clkdiv/s_axi_aresetn fabric/ARESETN fabric/S00_ARESETN fabric/M00_ARESETN fabric/M01_ARESETN crossing/s_axi_aresetn guard/aresetn
wire_poc clkdiv/ref_clk crossing/m_axi_aclk spi/s_axi_aclk spi/ext_spi_clk
wire_poc clkdiv/local_resetn crossing/m_axi_aresetn spi/s_axi_aresetn
wire_poc quiescent guard/site_idle
wire_poc guard/quiescent clkdiv/quiescent
wire_poc spi/ip2intc_irpt guard/spi_irq_async
create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 one
set_property CONFIG.CONST_VAL 1 [get_bd_cells one]
foreach name {ss_i spisel sck_i io0_i io2_i io3_i} {
    if {[llength [get_bd_pins -quiet spi/$name]]} {wire_poc one/dout spi/$name}
}
foreach name {sck_o sck_t io0_o io0_t ss_o ss_t io1_i} {
    make_bd_pins_external -name $name [get_bd_pins spi/$name]
}
assign_bd_address -offset 0x00000000 -range 4K -target_address_space [get_bd_addr_spaces S_AXI] [get_bd_addr_segs -of_objects [get_bd_intf_pins clkdiv/S_AXI]]
assign_bd_address -offset 0x00010000 -range 64K -target_address_space [get_bd_addr_spaces S_AXI] [get_bd_addr_segs -of_objects [get_bd_intf_pins guard/S_AXI]]
assign_bd_address -offset 0x00010000 -range 64K -target_address_space [get_bd_addr_spaces -of_objects [get_bd_intf_pins guard/M_AXI]] [get_bd_addr_segs -of_objects [get_bd_intf_pins spi/AXI_LITE]]
validate_bd_design
if {[get_property CONFIG.ACLK_ASYNC [get_bd_cells crossing]] != 1 ||
    [get_property CONFIG.C_SCK_RATIO [get_bd_cells spi]] != 2 ||
    [get_property CONFIG.Async_Clk [get_bd_cells spi]] != 0} {error "SPI_CLOCK_POC_IP_CONFIG"}
save_bd_design
set bd [get_files */spi_clock_poc.bd]
generate_target all $bd
add_files -norecurse [make_wrapper -files $bd -top]
set_property top spi_clock_poc_wrapper [current_fileset]
add_files -fileset sim_1 -norecurse [list [file join $pl verification/models/native_protocol_peers.sv] [file join $pl sim/spi_clock_native_tb.sv]]
set_property top spi_clock_native_tb [get_filesets sim_1]
set_property -name {xsim.simulate.runtime} -value {all} -objects [get_filesets sim_1]
update_compile_order -fileset sources_1
update_compile_order -fileset sim_1
puts "SPI_CLOCK_POC_NATIVE_IP: AXI Quad SPI 3.2, AXI Clock Converter 2.1"
launch_simulation -simset sim_1 -mode behavioral
close_sim -quiet
