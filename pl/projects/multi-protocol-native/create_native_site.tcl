# Shared source-only BD helper for the new board-specific projects.
# Caller owns PS7, fabric, reset generation, clock constraints, mux and pad wiring.
# Never load a board or program a DUT. No native IP is simulated by this helper.
namespace eval plasma_native {
    proc addresses {site} {
        if {![string is integer -strict $site] || $site < 1 || $site > 4} {
            error "NATIVE_SITE_ID_OUT_OF_RANGE"
        }
        set result {}
        foreach {kind base} {uart 0x43100000 spi 0x43200000 iic 0x43300000 gpio 0x43400000} {
            dict set result $kind [format 0x%08X [expr {$base + ($site-1)*0x10000}]]
        }
        return $result
    }
    proc require_one {objects label} {
        if {[llength $objects] != 1} {error "NATIVE_BD_OBJECT_REQUIRED:$label"}
        return [lindex $objects 0]
    }
    proc create {site axi_clk axi_resetn uart_clk spi_clk masters ps_space} {
        set offsets [addresses $site]
        if {[llength $masters] != 3 || [llength [lsort -unique $masters]] != 3} {
            error "NATIVE_BD_REQUIRES_THREE_DISTINCT_AXI_MASTERS"
        }
        set uart uart_site$site
        set spi spi_site$site
        set iic iic_site$site
        create_bd_cell -type ip -vlnv xilinx.com:ip:axi_uart16550:2.0 $uart
        create_bd_cell -type ip -vlnv xilinx.com:ip:axi_quad_spi:3.2 $spi
        create_bd_cell -type ip -vlnv xilinx.com:ip:axi_iic:2.1 $iic
        # Candidate references 96 MHz XIN, 32 MHz ext_spi_clk, 100 MHz AXI.
        # Caller must generate/verify actual clocks; not runtime speed controls.
        set_property -dict [list CONFIG.C_HAS_EXTERNAL_XIN 1] [get_bd_cells $uart]
        set_property -dict [list CONFIG.C_SPI_MODE 0 CONFIG.C_XIP_MODE 0 \
            CONFIG.C_TYPE_OF_AXI4_INTERFACE 0 CONFIG.C_NUM_TRANSFER_BITS 8 \
            CONFIG.C_NUM_SS_BITS 1 CONFIG.C_USE_STARTUP 0 \
            CONFIG.C_SCK_RATIO 32 CONFIG.C_FIFO_DEPTH 256] [get_bd_cells $spi]
        set_property -dict [list CONFIG.IIC_FREQ_KHZ 100] [get_bd_cells $iic]
        foreach cell [list $uart $spi $iic] master $masters kind {uart spi iic} {
            set intf [require_one [get_bd_intf_pins -quiet $cell/S_AXI] $cell/S_AXI]
            connect_bd_intf_net $master $intf
            connect_bd_net $axi_clk [require_one [get_bd_pins -quiet $cell/s_axi_aclk] $cell/clock]
            connect_bd_net $axi_resetn [require_one [get_bd_pins -quiet $cell/s_axi_aresetn] $cell/reset]
            set seg [require_one [get_bd_addr_segs -of_objects $intf] $cell/segment]
            assign_bd_address -offset [dict get $offsets $kind] -range 64K \
                -target_address_space $ps_space $seg
        }
        connect_bd_net $uart_clk [require_one [get_bd_pins -quiet $uart/xin] $uart/xin]
        connect_bd_net $spi_clk [require_one [get_bd_pins -quiet $spi/ext_spi_clk] $spi/ext_spi_clk]
        return [dict create uart $uart spi $spi iic $iic \
            irq [list [require_one [get_bd_pins -quiet $uart/ip2intc_irpt] $uart/irq] \
                      [require_one [get_bd_pins -quiet $spi/ip2intc_irpt] $spi/irq] \
                      [require_one [get_bd_pins -quiet $iic/iic2intc_irpt] $iic/irq]]]
    }
}
