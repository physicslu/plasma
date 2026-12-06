# Shared source-only BD helper; no hardware access.
namespace eval plasma_native {
    proc config {site_count swd uart spi iic} {
        if {$site_count ni {1 2 4}} {error "SITE_COUNT_UNSUPPORTED"}
        foreach flag [list $swd $uart $spi $iic] {
            if {$flag ni {0 1}} {error "PROTOCOL_ENABLE_INVALID"}
        }
        if {!($swd || $uart || $spi || $iic)} {error "NO_PROTOCOL_ENABLED"}
        return [dict create SITE_COUNT $site_count ENABLE_SWD $swd ENABLE_UART $uart ENABLE_SPI $spi ENABLE_IIC $iic]
    }
    proc validate {cfg} {
        if {[lsort [dict keys $cfg]] ne [lsort {SITE_COUNT ENABLE_SWD ENABLE_UART ENABLE_SPI ENABLE_IIC}]} {
            error "CONFIG_KEYS_INVALID"
        }
        return [config [dict get $cfg SITE_COUNT] [dict get $cfg ENABLE_SWD] [dict get $cfg ENABLE_UART] [dict get $cfg ENABLE_SPI] [dict get $cfg ENABLE_IIC]]
    }
    proc enabled {cfg kind} {
        return [dict get $cfg ENABLE_[string toupper $kind]]
    }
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
    proc clock_address {site} {
        addresses $site
        return [format 0x%08X [expr {0x43600000+($site-1)*0x10000}]]
    }
    proc swd_address {site} {
        addresses $site
        return [lindex {0x43C01000 0x43C02000 0x43C04000 0x43C05000} [expr {$site-1}]]
    }
    # Stable PS-visible interrupt ABI. Disabled engines and absent Sites
    # retain their slot, driven by a real constant-zero net.
    proc irq_sources {cfg} {
        set cfg [validate $cfg]
        set sources {}
        for {set site 1} {$site <= 4} {incr site} {
            foreach kind {gpio swd uart spi iic} irq {irq site_irq ip2intc_irpt ip2intc_irpt iic2intc_irpt} {
                if {$site <= [dict get $cfg SITE_COUNT] && ($kind eq "gpio" || [enabled $cfg $kind])} {
                    if {$kind eq "spi"} {
                        lappend sources spi_bus_site$site/spi_irq_sync
                    } else {
                        lappend sources ${kind}_site$site/$irq
                    }
                } else {
                    lappend sources zero/dout
                }
            }
        }
        return $sources
    }
    proc wire_fixed_irqs {cfg} {
        set sources [irq_sources $cfg]
        create_bd_cell -type ip -vlnv xilinx.com:ip:xlconcat:2.1 irq_concat
        set_property CONFIG.NUM_PORTS [llength $sources] [get_bd_cells irq_concat]
        set k 0
        foreach source $sources {
            set sink irq_concat/In$k
            connect_bd_net [require_one [get_bd_pins -quiet $source] $source] \
                [require_one [get_bd_pins -quiet $sink] $sink]
            incr k
        }
    }
    proc plan {cfg} {
        set cfg [validate $cfg]
        set windows [list [list common 0x43C03000 4096] [list lt02 0x43C0F000 4096] [list irq 0x43500000 65536]]
        set caps 0
        foreach kind {swd uart spi iic} bit {0 1 2 3} {
            if {[enabled $cfg $kind]} {set caps [expr {$caps | (1 << $bit)}]}
        }
        if {[enabled $cfg spi]} {set caps [expr {$caps | 0x10}]}
        set n [dict get $cfg SITE_COUNT]
        for {set s 1} {$s <= $n} {incr s} {
            set a [addresses $s]
            if {[enabled $cfg swd]} {lappend windows [list swd_site$s [swd_address $s] 4096]}
            if {[enabled $cfg spi]} {lappend windows [list clkdiv_site$s [clock_address $s] 4096]}
            foreach kind {uart spi iic gpio} {
                if {$kind eq "gpio" || [enabled $cfg $kind]} {
                    set name [expr {$kind eq "spi" ? "spi_bus_site$s" : "${kind}_site$s"}]
                    lappend windows [list $name [dict get $a $kind] 65536]
                }
            }
        }
        return [dict create irq_sources [irq_sources $cfg] windows $windows capabilities $caps site_present [expr {(1 << $n)-1}] site_ready 0 num_mi [llength $windows] root_mi [expr {3+$n}] site_mi [expr {1+([llength $windows]-3-$n)/$n}]]
    }
    proc require_one {objects label} {
        if {[llength $objects] != 1} {error "NATIVE_BD_OBJECT_REQUIRED:$label"}
        return [lindex $objects 0]
    }
    # Z020 Universal routed -2/-8 ps: Site crossbar decode feeding the SWD-v5
    # write/FIFO enable. Register the Site fabric SWD master port (M01) with
    # an AMD AXI register slice: latency only, unchanged SWD ABI and safety.
    proc site_regslice_mi {cfg fabric} {
        if {[regexp {^site[1-4]_axi$} $fabric] && [enabled $cfg swd]} {return {1}}
        return {}
    }
    # masters is a dict keyed by enabled native protocol; no dummy IPs.
    proc create {cfg site axi_clk axi_resetn uart_clk masters ps_space} {
        set cfg [validate $cfg]
        set offsets [addresses $site]
        if {$site > [dict get $cfg SITE_COUNT]} {error "SITE_NOT_COMPILED"}
        set kinds {}
        foreach kind {uart spi iic} {
            if {[enabled $cfg $kind]} {lappend kinds $kind}
        }
        set expected_masters $kinds
        if {[enabled $cfg spi]} {lappend expected_masters clkdiv}
        if {[lsort [dict keys $masters]] ne [lsort $expected_masters] ||
            [llength [lsort -unique [dict values $masters]]] != [llength $expected_masters]} {
            error "NATIVE_BD_MASTER_MAP_MISMATCH"
        }
        set result [dict create irq {}]
        foreach kind $kinds {
            set cell ${kind}_site$site
            switch $kind {
                uart {
                    create_bd_cell -type ip -vlnv xilinx.com:ip:axi_uart16550:2.0 $cell
                    set_property -dict [list CONFIG.C_HAS_EXTERNAL_XIN 1 CONFIG.C_EXTERNAL_XIN_CLK_HZ_d 48 CONFIG.C_HAS_EXTERNAL_RCLK 0] [get_bd_cells $cell]
                    connect_bd_net $uart_clk [require_one [get_bd_pins -quiet $cell/xin] $cell/xin]
                    set irq ip2intc_irpt
                }
                spi {
                    # Same native AMD topology as the passing guarded XSim.
                    set div clkdiv_site$site
                    set guard spi_bus_site$site
                    set cc spi_cross_site$site
                    create_bd_cell -type module -reference spi_clock_divider_axi $div
                    set_property CONFIG.AXI_BASE_ADDRESS [clock_address $site] [get_bd_cells $div]
                    create_bd_cell -type module -reference spi_clock_bus_guard $guard
                    create_bd_cell -type ip -vlnv xilinx.com:ip:axi_clock_converter:2.1 $cc
                    set_property -dict [list CONFIG.PROTOCOL AXI4LITE CONFIG.ADDR_WIDTH 32 CONFIG.DATA_WIDTH 32 CONFIG.ACLK_ASYNC 1] [get_bd_cells $cc]
                    create_bd_cell -type ip -vlnv xilinx.com:ip:axi_quad_spi:3.2 $cell
                    set_property -dict [list CONFIG.C_SPI_MODE 0 CONFIG.C_XIP_MODE 0 \
                        CONFIG.C_TYPE_OF_AXI4_INTERFACE 0 CONFIG.C_NUM_TRANSFER_BITS 8 \
                        CONFIG.C_NUM_SS_BITS 1 CONFIG.C_USE_STARTUP 0 \
                        CONFIG.C_SCK_RATIO 2 CONFIG.Async_Clk 0 CONFIG.C_FIFO_DEPTH 256] [get_bd_cells $cell]
                    foreach obj [list $div/s_axi_aclk $guard/aclk $cc/s_axi_aclk] {
                        connect_bd_net $axi_clk [get_bd_pins $obj]
                    }
                    foreach obj [list $div/s_axi_aresetn $guard/aresetn $cc/s_axi_aresetn] {
                        connect_bd_net $axi_resetn [get_bd_pins $obj]
                    }
                    foreach obj [list $cc/m_axi_aclk $cell/s_axi_aclk $cell/ext_spi_clk] {
                        connect_bd_net [get_bd_pins $div/ref_clk] [get_bd_pins $obj]
                    }
                    foreach obj [list $cc/m_axi_aresetn $cell/s_axi_aresetn] {
                        connect_bd_net [get_bd_pins $div/local_resetn] [get_bd_pins $obj]
                    }
                    connect_bd_net [get_bd_pins $guard/quiescent] [get_bd_pins $div/quiescent]
                    connect_bd_net [get_bd_pins $cell/ip2intc_irpt] [get_bd_pins $guard/spi_irq_async]
                    connect_bd_intf_net [dict get $masters clkdiv] [get_bd_intf_pins $div/S_AXI]
                    connect_bd_intf_net [dict get $masters spi] [get_bd_intf_pins $guard/S_AXI]
                    connect_bd_intf_net [get_bd_intf_pins $guard/M_AXI] [get_bd_intf_pins $cc/S_AXI]
                    connect_bd_intf_net [get_bd_intf_pins $cc/M_AXI] [get_bd_intf_pins $cell/AXI_LITE]
                    assign_bd_address -offset [clock_address $site] -range 4K -target_address_space $ps_space [get_bd_addr_segs -of_objects [get_bd_intf_pins $div/S_AXI]]
                    assign_bd_address -offset [dict get $offsets spi] -range 64K -target_address_space $ps_space [get_bd_addr_segs -of_objects [get_bd_intf_pins $guard/S_AXI]]
                    assign_bd_address -offset [dict get $offsets spi] -range 64K -target_address_space [get_bd_addr_spaces -of_objects [get_bd_intf_pins $guard/M_AXI]] [get_bd_addr_segs -of_objects [get_bd_intf_pins $cell/AXI_LITE]]
                    dict set result spi $cell
                    dict set result clkdiv $div
                    dict set result spi_bus $guard
                    dict lappend result irq [get_bd_pins $guard/spi_irq_sync]
                    continue
                }
                iic {
                    create_bd_cell -type ip -vlnv xilinx.com:ip:axi_iic:2.1 $cell
                    set_property -dict [list CONFIG.IIC_FREQ_KHZ 100] [get_bd_cells $cell]
                    set irq iic2intc_irpt
                }
            }
            set bus [expr {$kind eq "spi" ? "AXI_LITE" : "S_AXI"}]
            set intf [require_one [get_bd_intf_pins -quiet $cell/$bus] $cell/$bus]
            connect_bd_intf_net [dict get $masters $kind] $intf
            # All native AXI-Lite slaves share the 100 MHz fabric clock/reset.
            connect_bd_net $axi_clk [require_one [get_bd_pins -quiet $cell/s_axi_aclk] $cell/clock]
            connect_bd_net $axi_resetn [require_one [get_bd_pins -quiet $cell/s_axi_aresetn] $cell/reset]
            set seg [require_one [get_bd_addr_segs -of_objects $intf] $cell/segment]
            assign_bd_address -offset [dict get $offsets $kind] -range 64K -target_address_space $ps_space $seg
            dict set result $kind $cell
            dict lappend result irq [require_one [get_bd_pins -quiet $cell/$irq] $cell/irq]
        }
        return $result
    }
}
