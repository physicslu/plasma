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
# Z020 Universal: routed baseline missed 100 MHz setup by 8 ps on
# SWD ownership -> GPIO route-commit CE (77% routing delay).
# Enable pre-route physical optimization for this profile only; no RTL,
# clock, safety or timing-exception changes. Retain strict post-route gates.
if {$target eq "pynq-z2" && [dict get $cfg SITE_COUNT] == 4 &&
    [dict get [plasma_native::plan $cfg] capabilities] == 15} {
    set_property STEPS.PHYS_OPT_DESIGN.IS_ENABLED true [get_runs impl_1]
    set_property STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE Explore [get_runs impl_1]
    puts "MULTI_IMPL_PROFILE Z020_UNIVERSAL_PRE_ROUTE_PHYS_OPT_EXPLORE"
} else {
    puts "MULTI_IMPL_PROFILE DEFAULT"
}
launch_runs impl_1 -to_step route_design -jobs 4
wait_on_run impl_1
if {![string match "*Complete!*" [get_property STATUS [get_runs impl_1]]]} {error "MULTI_IMPL_FAIL"}
open_run impl_1
report_utilization -file [file join $reports utilization.rpt]
report_timing_summary -file [file join $reports timing_summary.rpt]
report_drc -file [file join $reports drc.rpt]
report_methodology -file [file join $reports methodology.rpt]
report_io -file [file join $reports io.rpt]
report_cdc -file [file join $reports cdc.rpt]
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
