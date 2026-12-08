set here [file dirname [file normalize [info script]]]
source [file join $here create_project.tcl]
set reports [file join $build_dir reports]
file mkdir $reports
launch_runs synth_1 -jobs 4
wait_on_run synth_1
if {![string match "*Complete!*" [get_property STATUS [get_runs synth_1]]]} {error "MULTI_SYNTH_FAIL"}
open_run synth_1
report_utilization -file [file join $reports synth_utilization.rpt]
close_design
# The congested 7z010 four-Site candidate missed setup at the
# SPI tristate -> router diagnostic sampler after routing. Try timing-driven
# pre-route physical optimization and route exploration, without changing
# any clock period, path exception, pin safety logic or signoff threshold.
if {$target eq "z7-lite" && [dict get $cfg SITE_COUNT] == 4 && [plasma_native::enabled $cfg spi]} {
    set_property STEPS.PHYS_OPT_DESIGN.IS_ENABLED true [get_runs impl_1]
    set_property STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE AggressiveExplore [get_runs impl_1]
    set_property STEPS.ROUTE_DESIGN.ARGS.DIRECTIVE Explore [get_runs impl_1]
    puts "MULTI_Z7010_TIMING_RECOVERY_PRE_ROUTE"
}
launch_runs impl_1 -to_step route_design -jobs 4
wait_on_run impl_1
if {![string match "*Complete!*" [get_property STATUS [get_runs impl_1]]] &&
    ![string match "*Failed Timing*" [get_property STATUS [get_runs impl_1]]]} {error "MULTI_IMPL_FAIL"}
open_run impl_1
# Uniform for every profile: post-route physical optimization only when the
# routed design misses setup (the pre-route Explore pass was a measured no-op:
# post-place WNS already positive). Strict WNS/WHS/DRC gates below unchanged.
set pre [get_property SLACK [get_timing_paths -setup -max_paths 1]]
puts "MULTI_ROUTED_WNS $pre"
if {$pre < 0} {
    phys_opt_design -directive AggressiveExplore
    puts "MULTI_POST_ROUTE_PHYS_OPT WNS=[get_property SLACK [get_timing_paths -setup -max_paths 1]]"
}
# Hold-only failure is independent of setup. Run a bounded, documented
# post-route hold correction instead of declaring success on WNS alone.
# No timing relaxation, false path, clock changes or functional RTL edits.
set pre_hold [get_property SLACK [get_timing_paths -hold -max_paths 1]]
puts "MULTI_ROUTED_WHS $pre_hold"
if {$pre_hold < 0} {
    phys_opt_design -aggressive_hold_fix
    puts "MULTI_POST_ROUTE_HOLD_OPT WNS=[get_property SLACK [get_timing_paths -setup -max_paths 1]] WHS=[get_property SLACK [get_timing_paths -hold -max_paths 1]]"
}
if {[plasma_native::enabled $cfg spi]} {
    set iob_report [open [file join $reports spi_router_iob.rpt] w]
    for {set site 1} {$site <= [dict get $cfg SITE_COUNT]} {incr site} {
        foreach suffix {
            NO_DUAL_QUAD_MODE.QSPI_NORMAL/IO1_I_REG
            NO_DUAL_QUAD_MODE.QSPI_NORMAL/QSPI_LEGACY_MD_GEN.QSPI_CORE_INTERFACE_I/LOGIC_FOR_MD_0_GEN.SPI_MODULE_I/RATIO_NOT_EQUAL_4_GENERATE.SCK_O_NQ_4_NO_STARTUP_USED.SCK_O_NE_4_FDRE_INST
        } {
            set name system_i/spi_site${site}/U0/$suffix
            set cells [get_cells -hierarchical -filter "NAME == $name"]
            if {[llength $cells] != 1} {error "MULTI_SPI_ROUTER_IOB_CELL_MISSING:$name"}
            set property [get_property IOB $cells]
            if {![string equal -nocase $property false] && $property ne "0"} {
                error "MULTI_SPI_ROUTER_IOB_PROPERTY_MISMATCH:$name:$property"
            }
            puts $iob_report "$name IOB=$property"
        }
    }
    close $iob_report
    for {set s 1} {$s <= [dict get $cfg SITE_COUNT]} {incr s} {
        set clk [get_clocks -quiet spi_site${s}_fastest]
        if {[llength $clk] != 1 || abs([get_property PERIOD $clk]-20.0)>0.001} {
            error "MULTI_SPI_FASTEST_CLOCK_MISSING:$s"
        }
    }
    report_clocks -file [file join $reports clocks.rpt]
    report_clock_utilization -file [file join $reports clock_utilization.rpt]
}
report_utilization -file [file join $reports utilization.rpt]
report_timing_summary -file [file join $reports timing_summary.rpt]
report_drc -file [file join $reports drc.rpt]
report_methodology -file [file join $reports methodology.rpt]
report_io -file [file join $reports io.rpt]
report_cdc -file [file join $reports cdc.rpt]
report_cdc -details -file [file join $reports cdc_details.rpt]
# Read-only routed netlist evidence for native UART XIN fanout (CDC-11).
# Do not waive or change any path, IP, clock or implementation constraint.
# Report actual stage identity, ASYNC_REG, immediate loads and combinational
# timing endpoints; an empty/missing chain or shared endpoint is evidence
# for review, not an automatically accepted exception.
if {[plasma_native::enabled $cfg uart]} {
    set uart_cdc_file [open [file join $reports uart_xin_structure.rpt] w]
    set uart_cdc_ends [dict create]
    set uart_cdc_sites [dict get $cfg SITE_COUNT]
    for {set site 1} {$site <= $uart_cdc_sites} {incr site} {
        puts $uart_cdc_file "SITE $site"
        for {set stage 0} {$stage < 4} {incr stage} {
            set name [format {system_i/uart_site%d/U0/XUART_I_1/GENERATING_EXTERNAL_XIN.XIN_CDC/syncstages_ff_reg[%d]} $site $stage]
            set cells [get_cells -hierarchical -quiet -filter "NAME == $name"]
            if {[llength $cells] != 1} {
                puts $uart_cdc_file "MISSING_OR_AMBIGUOUS $name count=[llength $cells]"
                continue
            }
            set q [get_pins -quiet -of_objects $cells -filter {REF_PIN_NAME == Q}]
            set d [get_pins -quiet -of_objects $cells -filter {REF_PIN_NAME == D}]
            set clkpin [get_pins -quiet -of_objects $cells -filter {REF_PIN_NAME == C}]
            puts $uart_cdc_file "STAGE $stage $name ASYNC_REG=[get_property ASYNC_REG $cells] REF_NAME=[get_property REF_NAME $cells]"
            if {[llength $q] != 1 || [llength $d] != 1 || [llength $clkpin] != 1} {
                puts $uart_cdc_file "PIN_IDENTITY_UNPROVEN $name"
                continue
            }
            puts $uart_cdc_file "CLOCK [get_clocks -quiet -of_objects $clkpin]"
            set in_nets [get_nets -quiet -segments -of_objects $d]
            set out_nets [get_nets -quiet -segments -of_objects $q]
            set drivers [get_pins -quiet -leaf -of_objects $in_nets -filter {DIRECTION == OUT}]
            set loads [get_pins -quiet -leaf -of_objects $out_nets -filter {DIRECTION == IN}]
            puts $uart_cdc_file "INPUT_DRIVERS [lsort -unique $drivers]"
            puts $uart_cdc_file "OUTPUT_LOADS [lsort -unique $loads]"
            if {$stage == 3} {
                set endpoints [lsort -unique [all_fanout -flat -endpoints_only -from $q]]
                dict set uart_cdc_ends $site $endpoints
                puts $uart_cdc_file "LAST_STAGE_ENDPOINT_COUNT [llength $endpoints]"
                foreach endpoint $endpoints {puts $uart_cdc_file "ENDPOINT $endpoint"}
            }
        }
    }
    for {set left 1} {$left <= $uart_cdc_sites} {incr left} {
        for {set right [expr {$left+1}]} {$right <= $uart_cdc_sites} {incr right} {
            if {![dict exists $uart_cdc_ends $left] || ![dict exists $uart_cdc_ends $right]} {
                puts $uart_cdc_file "ENDPOINT_OVERLAP $left $right UNPROVEN"
                continue
            }
            set overlap {}
            foreach endpoint [dict get $uart_cdc_ends $left] {
                if {$endpoint in [dict get $uart_cdc_ends $right]} {lappend overlap $endpoint}
            }
            puts $uart_cdc_file "ENDPOINT_OVERLAP $left $right count=[llength $overlap] $overlap"
        }
    }
    close $uart_cdc_file
}
check_timing -verbose -file [file join $reports check_timing.rpt]
set s [get_timing_paths -setup -max_paths 1]
set h [get_timing_paths -hold -max_paths 1]
if {[llength $s] != 1 || [llength $h] != 1} {error "MULTI_TIMING_PATHS_MISSING"}
set wns [get_property SLACK $s]
set whs [get_property SLACK $h]
puts "MULTI_SLACK WNS=$wns WHS=$whs"
if {$wns < 0 || $whs < 0} {error "MULTI_TIMING_FAIL"}
foreach v [concat [get_drc_violations -quiet] [get_methodology_violations -quiet]] {
    if {[get_property SEVERITY $v] in {Error {Critical Warning}}} {error "MULTI_BLOCKING_DRC_OR_METHODOLOGY"}
}
set dest [file join $build_dir artifacts]
file mkdir $dest
write_bitstream [file join $dest system_wrapper.bit]
set hwh [glob -nocomplain -types f [file join $build_dir project plasma_multi.gen sources_1 bd system hw_handoff *.hwh]]
if {[llength $hwh] != 1} {error "MULTI_HWH_MISSING_OR_AMBIGUOUS"}
file copy [lindex $hwh 0] [file join $dest system.hwh]
puts "MULTI_HOST_BUILD_OUTPUT_READY_REVIEW_REQUIRED"
