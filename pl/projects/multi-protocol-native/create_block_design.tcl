# One shared BD generator; board profile only changes PS preset and pins.
proc pin {name} {plasma_native::require_one [get_bd_pins -quiet $name] $name}
proc intf {name} {plasma_native::require_one [get_bd_intf_pins -quiet $name] $name}
proc net {source args} {
    set sinks {}
    foreach name $args {lappend sinks [pin $name]}
    connect_bd_net [pin $source] {*}$sinks
}
proc optional_net {source sink} {
    if {[llength [get_bd_pins -quiet $sink]] == 1} {net $source $sink}
}
proc fabric {name mi upstream} {
    if {$mi < 1 || $mi > 16} {error "FABRIC_MI_LIMIT"}
    create_bd_cell -type ip -vlnv xilinx.com:ip:axi_interconnect:2.1 $name
    set props [list CONFIG.NUM_SI 1 CONFIG.NUM_MI $mi]
    # Fourth build showed PS7 GP0 -> SWD FIFO write-enable as critical.
    # Insert AMD register slices at root ingress and per-Site egress.
    if {$name eq "root_axi"} {
        lappend props CONFIG.S00_HAS_REGSLICE 1
        for {set k 3} {$k < $mi} {incr k} {
            lappend props [format CONFIG.M%02d_HAS_REGSLICE $k] 1
        }
    }
    foreach k [plasma_native::site_regslice_mi $::cfg $name] {
        lappend props [format CONFIG.M%02d_HAS_REGSLICE $k] 1
    }
    set_property -dict $props [get_bd_cells $name]
    connect_bd_intf_net [intf $upstream] [intf $name/S00_AXI]
    net ps7_0/FCLK_CLK0 $name/ACLK $name/S00_ACLK
    net reset_100m/peripheral_aresetn $name/ARESETN $name/S00_ARESETN
    # Single 100 MHz AXI domain: no interconnect clock conversion. Native SPI
    # crosses to its 50 MHz ext_spi_clk inside the AMD IP (Async_Clk=1 CDC).
    for {set m 0} {$m < $mi} {incr m} {
        set p [format M%02d $m]
        net ps7_0/FCLK_CLK0 $name/${p}_ACLK
        net reset_100m/peripheral_aresetn $name/${p}_ARESETN
    }
}
proc bind_slave {cell upstream offset size} {
    set slave [intf $cell/S_AXI]
    connect_bd_intf_net [intf $upstream] $slave
    net ps7_0/FCLK_CLK0 $cell/s_axi_aclk
    net reset_100m/peripheral_aresetn $cell/s_axi_aresetn
    set seg [plasma_native::require_one [get_bd_addr_segs -of_objects $slave] $cell/seg]
    assign_bd_address -offset $offset -range $size -target_address_space [get_bd_addr_spaces ps7_0/Data] $seg
}
create_bd_design system
set ps [create_bd_cell -type ip -vlnv xilinx.com:ip:processing_system7:5.5 ps7_0]
if {$target eq "pynq-z2"} {
    apply_bd_automation -rule xilinx.com:bd_rule:processing_system7 \
        -config {make_external "FIXED_IO, DDR" apply_board_preset "1" Master "Disable" Slave "Disable"} $ps
} else {
    # Engineering-only PL build: no verified Z7-LITE PS7 DDR/MIO preset.
    # Retain board-specific oscillator value, never reuse PYNQ-Z2 preset.
    make_bd_intf_pins_external [intf ps7_0/DDR]
    make_bd_intf_pins_external [intf ps7_0/FIXED_IO]
    set_property CONFIG.PCW_CRYSTAL_PERIPHERAL_FREQMHZ [dict get $board crystal] $ps
}
set_property -dict [list CONFIG.PCW_GPIO_EMIO_GPIO_ENABLE 0 CONFIG.PCW_USE_M_AXI_GP0 1 \
    CONFIG.PCW_EN_CLK0_PORT 1 CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ 100 \
    CONFIG.PCW_USE_FABRIC_INTERRUPT 1 CONFIG.PCW_IRQ_F2P_INTR 1] $ps
create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 zero
set_property CONFIG.CONST_VAL 0 [get_bd_cells zero]
create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 one
set_property CONFIG.CONST_VAL 1 [get_bd_cells one]
create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset:5.0 reset_100m
net ps7_0/FCLK_CLK0 ps7_0/M_AXI_GP0_ACLK reset_100m/slowest_sync_clk
net ps7_0/FCLK_RESET0_N reset_100m/ext_reset_in
# aux_reset_in polarity is propagated ACTIVE_LOW (C_AUX_RESET_HIGH=0): tie it
# inactive HIGH. A zero tie-off held every PL peripheral in reset (V1 sim).
net one/dout reset_100m/aux_reset_in
net zero/dout reset_100m/mb_debug_sys_rst
set uart_clk {}
set spi_clk {}
if {[plasma_native::enabled $cfg uart] || [plasma_native::enabled $cfg spi]} {
    create_bd_cell -type ip -vlnv xilinx.com:ip:clk_wiz:6.0 ref_clocks
    set props [list CONFIG.PRIM_IN_FREQ 100 CONFIG.PRIM_SOURCE No_buffer CONFIG.USE_RESET false]
    if {[plasma_native::enabled $cfg uart]} {
        lappend props CONFIG.CLKOUT1_REQUESTED_OUT_FREQ 48
        set uart_clk [pin ref_clocks/clk_out1]
        if {[plasma_native::enabled $cfg spi]} {
            lappend props CONFIG.CLKOUT2_USED true CONFIG.CLKOUT2_REQUESTED_OUT_FREQ 50
        }
    } else {
        lappend props CONFIG.CLKOUT1_REQUESTED_OUT_FREQ 50
    }
    set_property -dict $props [get_bd_cells ref_clocks]
    if {[plasma_native::enabled $cfg spi]} {
        set spi_clk [pin ref_clocks/[expr {[plasma_native::enabled $cfg uart] ? "clk_out2" : "clk_out1"}]]
    }
    net ps7_0/FCLK_CLK0 ref_clocks/clk_in1
    net ref_clocks/locked reset_100m/dcm_locked
    # SPI ext_spi_clk: phase-related 50 MHz (100/2) from the same clocking wizard.
} else {
    net one/dout reset_100m/dcm_locked
}
set layout [plasma_native::plan $cfg]
set n [dict get $cfg SITE_COUNT]
fabric root_axi [dict get $layout root_mi] ps7_0/M_AXI_GP0
create_bd_cell -type module -reference opp_common_axi_lite_v1 opp_common
set_property -dict [list CONFIG.IMAGE_ID "128'h$::env(PLASMA_IMAGE_ID)" \
    CONFIG.BUILD_ID "128'h[string range $::env(PLASMA_SOURCE_SHA) 0 31]" \
    CONFIG.CAPABILITIES [format {64'h%016X} [dict get $layout capabilities]] \
    CONFIG.SITE_PRESENT [format {32'h%08X} [dict get $layout site_present]] \
    CONFIG.SITE_READY {32'h00000000}] [get_bd_cells opp_common]
bind_slave opp_common root_axi/M00_AXI 0x43C03000 4K
create_bd_cell -type module -reference pl_mmio_loopback_axi_lite lt02_diag
set_property CONFIG.AXI_BASE_ADDRESS 0x43C0F000 [get_bd_cells lt02_diag]
bind_slave lt02_diag root_axi/M01_AXI 0x43C0F000 4K
create_bd_cell -type ip -vlnv xilinx.com:ip:axi_intc:4.1 irq_ctrl
bind_slave irq_ctrl root_axi/M02_AXI 0x43500000 64K
for {set s 1} {$s <= $n} {incr s} {
    set a [plasma_native::addresses $s]
    set fab site${s}_axi
    fabric $fab [dict get $layout site_mi] root_axi/[format M%02d_AXI [expr {$s+2}]]
    set mux gpio_site$s
    set adapt adapter_site$s
    set pads pad_site$s
    create_bd_cell -type module -reference site_pin_axi_bd $mux
    set params {}
    foreach protocol {SWD UART SPI IIC} {
        lappend params CONFIG.ENABLE_$protocol [dict get $cfg ENABLE_$protocol]
    }
    set_property -dict $params [get_bd_cells $mux]
    bind_slave $mux $fab/M00_AXI [dict get $a gpio] 64K
    create_bd_cell -type module -reference site_native_signals $adapt
    create_bd_cell -type module -reference site_pad_guard $pads
    net ps7_0/FCLK_CLK0 $pads/clk
    net reset_100m/peripheral_aresetn $pads/rst_n
    # IP-2E development profile: no external PERMIT/FAULT pins. Guard inputs
    # are constant permit=1 / fault=0; the guard RTL and ABI 2.0 are unchanged.
    net one/dout $pads/permit_i
    net zero/dout $pads/fault_i
    net $pads/permit $mux/permit
    net $pads/fault $mux/fault
    net $pads/pad_in $mux/pad_in
    net $mux/pad_out $pads/pad_out
    net $mux/pad_oe $pads/pad_oe
    net $adapt/engine_out $mux/engine_out
    net $adapt/engine_oe $mux/engine_oe
    net $mux/engine_in $adapt/engine_in
    make_bd_pins_external -name site${s}_pads [pin $pads/pads]
    set m 1
    if {[plasma_native::enabled $cfg swd]} {
        set swd swd_site$s
        create_bd_cell -type module -reference plasma_swd_site_axi_core $swd
        set_property -dict [list CONFIG.SITE_ID $s CONFIG.SITE_BASE_ADDRESS [plasma_native::swd_address $s]] [get_bd_cells $swd]
        bind_slave $swd $fab/[format M%02d_AXI $m] [plasma_native::swd_address $s] 4K
        incr m
        foreach {src dst} {swclk_o swclk swclk_oe swclk_oe swdio_o swdio_o swdio_oe swdio_oe} {
            net $swd/$src $adapt/$dst
        }
        net $adapt/swdio_i $swd/swdio_i
        net $swd/site_owned $mux/swd_owned
    } else {
        net zero/dout $mux/swd_owned $adapt/swclk $adapt/swclk_oe $adapt/swdio_o $adapt/swdio_oe
    }
    set masters {}
    foreach kind {uart spi iic} {
        if {[plasma_native::enabled $cfg $kind]} {
            dict set masters $kind [intf $fab/[format M%02d_AXI $m]]
            incr m
        }
    }
    if {$m != [dict get $layout site_mi]} {error "SITE_FABRIC_COUNT_MISMATCH"}
    set native [plasma_native::create $cfg $s [pin ps7_0/FCLK_CLK0] [pin reset_100m/peripheral_aresetn] \
        $uart_clk $spi_clk $masters [get_bd_addr_spaces ps7_0/Data]]
    if {[dict exists $native uart]} {
        set uart [dict get $native uart]
        net $uart/sout $adapt/uart_tx
        net $uart/rtsn $adapt/uart_rts_n
        net $adapt/uart_rx $uart/sin
        net $adapt/uart_cts_n $uart/ctsn
        foreach p {dcdn dsrn rin} {optional_net one/dout $uart/$p}
    } else {
        net one/dout $adapt/uart_tx $adapt/uart_rts_n
    }
    if {[dict exists $native spi]} {
        set spi [dict get $native spi]
        foreach {src dst} {sck_o spi_sck_o sck_t spi_sck_t io0_o spi_mosi_o io0_t spi_mosi_t ss_o spi_cs_o ss_t spi_cs_t} {
            net $spi/$src $adapt/$dst
        }
        net $adapt/spi_miso_i $spi/io1_i
        net $adapt/spi_mosi_i $spi/io0_i
        foreach p {ss_i spisel sck_i io2_i io3_i} {optional_net one/dout $spi/$p}
    } else {
        net zero/dout $adapt/spi_sck_o $adapt/spi_mosi_o $adapt/spi_cs_o
        net one/dout $adapt/spi_sck_t $adapt/spi_mosi_t $adapt/spi_cs_t
    }
    if {[dict exists $native iic]} {
        set iic [dict get $native iic]
        foreach p {scl sda} {
            net $iic/${p}_o $adapt/iic_${p}_o
            net $iic/${p}_t $adapt/iic_${p}_t
            net $adapt/iic_${p}_i $iic/${p}_i
        }
    } else {
        net zero/dout $adapt/iic_scl_o $adapt/iic_sda_o
        net one/dout $adapt/iic_scl_t $adapt/iic_sda_t
    }
}
# Fixed hardware IRQ indices, independent of compiled Site count or mask.
plasma_native::wire_fixed_irqs $cfg
set_property -dict [list CONFIG.C_KIND_OF_INTR 0x00000000 CONFIG.C_KIND_OF_LVL 0xFFFFFFFF \
    CONFIG.C_IRQ_IS_LEVEL 1] [get_bd_cells irq_ctrl]
net irq_concat/dout irq_ctrl/intr
net irq_ctrl/irq ps7_0/IRQ_F2P
# Verify assigned addresses against source plan before target generation.
set regions [get_bd_addr_segs -of_objects [get_bd_addr_spaces ps7_0/Data]]
if {[llength $regions] != [dict get $layout num_mi]} {error "PS_ADDRESS_COUNT_MISMATCH"}
foreach item [dict get $layout windows] {
    lassign $item name offset size
    if {$name eq "common"} {set name opp_common}
    if {$name eq "lt02"} {set name lt02_diag}
    if {$name eq "irq"} {set name irq_ctrl}
    set seg [plasma_native::require_one [get_bd_addr_segs -of_objects [get_bd_addr_spaces ps7_0/Data] -filter "NAME =~ *$name*"] $name]
    if {[get_property OFFSET $seg] != $offset || [get_property RANGE $seg] != $size} {
        error "PS_ADDRESS_MISMATCH:$name"
    }
}
validate_bd_design
# Reset release contract on the propagated (validated) parameters: external
# FCLK_RESET0_N and aux are active-low, aux tied inactive high, debug low.
foreach rst [get_bd_cells reset_100m] {
    if {[get_property CONFIG.C_EXT_RESET_HIGH $rst] != 0 || [get_property CONFIG.C_AUX_RESET_HIGH $rst] != 0} {
        error "RESET_POLARITY_UNEXPECTED:$rst"
    }
    foreach {pin_name driver} {aux_reset_in one/dout mb_debug_sys_rst zero/dout} {
        set sink_net [plasma_native::require_one [get_bd_nets -of_objects [pin $rst/$pin_name]] $rst/$pin_name]
        if {$sink_net ne [plasma_native::require_one [get_bd_nets -of_objects [pin $driver]] $driver]} {
            error "RESET_TIE_OFF_MISMATCH:$rst/$pin_name"
        }
    }
}
# Check actual Vivado BD nets, not just the source plan, before generation.
if {[get_property CONFIG.NUM_PORTS [get_bd_cells irq_concat]] != 20 ||
    [get_property CONFIG.C_NUM_INTR_INPUTS [get_bd_cells irq_ctrl]] != 20} {
    error "FIXED_IRQ_WIDTH_MISMATCH"
}
set irq_report {}
set k 0
foreach source [dict get $layout irq_sources] {
    set sink irq_concat/In$k
    set source_net [plasma_native::require_one [get_bd_nets -of_objects [pin $source]] $source]
    set sink_net [plasma_native::require_one [get_bd_nets -of_objects [pin $sink]] $sink]
    if {$source_net ne $sink_net} {error "FIXED_IRQ_NET_MISMATCH:$k"}
    lappend irq_report "$k $source"
    incr k
}
foreach {source sink} {irq_concat/dout irq_ctrl/intr irq_ctrl/irq ps7_0/IRQ_F2P} {
    set source_net [plasma_native::require_one [get_bd_nets -of_objects [pin $source]] $source]
    set sink_net [plasma_native::require_one [get_bd_nets -of_objects [pin $sink]] $sink]
    if {$source_net ne $sink_net} {error "FIXED_IRQ_PARENT_NET_MISMATCH:$source"}
}
file mkdir [file join $build_dir reports]
set irq_file [open [file join $build_dir reports irq_map.rpt] w]
puts $irq_file [join $irq_report "\n"]
close $irq_file
save_bd_design
set bd [get_files */system.bd]
generate_target all $bd
add_files -norecurse [make_wrapper -files $bd -top]
set_property top system_wrapper [current_fileset]
update_compile_order -fileset sources_1
puts "MULTIPROTOCOL_BD_VALIDATED"
