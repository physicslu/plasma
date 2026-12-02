// Test-only wrapper (IP-2C): Sites 1 and 2 of the Universal Image, each the
// unmodified production chain
//   plasma_swd_site_axi_core -> site_native_signals -> site_pin_axi_bd
//   -> site_pad_guard (IOBUF functional model) -> 12 pads,
// wired exactly as pl/projects/multi-protocol-native/create_block_design.tcl
// (SWD at the ABI-v5 Site page, Pin Router at 0x43400000 + (s-1)*64 KiB,
// swd_owned = site_owned, other engines released). An independent Python
// SWD target is attached ONLY to Site 2 pads 0/1, so the route is what makes
// the wire reach it. The one-hot address decoder below stands in for the AMD
// AXI Interconnect (one outstanding transaction, as the C cores issue them);
// it is not the PS7/Interconnect and no electrical behaviour is modelled.
`timescale 1ns/1ps
module swd_pin_router_site_tb (
    input wire clk, rst_n,
    input wire [31:0] awaddr,
    input wire awvalid,
    output wire awready,
    input wire [31:0] wdata,
    input wire [3:0] wstrb,
    input wire wvalid,
    output wire wready,
    output wire [1:0] bresp,
    output wire bvalid,
    input wire bready,
    input wire [31:0] araddr,
    input wire arvalid,
    output wire arready,
    output wire [31:0] rdata,
    output wire [1:0] rresp,
    output wire rvalid,
    input wire rready,
    input wire permit1_i, fault1_i, permit2_i, fault2_i,
    input wire target_oe,
    input wire target_out,
    output wire [11:0] s1_pads_level,
    output wire [11:0] s2_pads_level,
    output wire [11:0] s1_drive,
    output wire [11:0] s2_drive,
    output wire s1_native_lock, s2_native_lock,
    output wire s1_swd_owned, s2_swd_owned
);
    wire [11:0] pads1, pads2;
    pullup u_p10 (pads1[0]); pullup u_p11 (pads1[1]); pullup u_p12 (pads1[2]);
    pullup u_p13 (pads1[3]); pullup u_p14 (pads1[4]); pullup u_p15 (pads1[5]);
    pullup u_p16 (pads1[6]); pullup u_p17 (pads1[7]); pullup u_p18 (pads1[8]);
    pullup u_p19 (pads1[9]); pullup u_p1a (pads1[10]); pullup u_p1b (pads1[11]);
    pullup u_p20 (pads2[0]); pullup u_p21 (pads2[1]); pullup u_p22 (pads2[2]);
    pullup u_p23 (pads2[3]); pullup u_p24 (pads2[4]); pullup u_p25 (pads2[5]);
    pullup u_p26 (pads2[6]); pullup u_p27 (pads2[7]); pullup u_p28 (pads2[8]);
    pullup u_p29 (pads2[9]); pullup u_p2a (pads2[10]); pullup u_p2b (pads2[11]);
    // Independent target on Site 2 pad 1 (SWDIO); pad 0 is its SWCLK input.
    assign pads2[1] = target_oe ? target_out : 1'bz;
    assign s1_pads_level = pads1;
    assign s2_pads_level = pads2;

    wire awready1, wready1, bvalid1, arready1, rvalid1;
    wire awready2, wready2, bvalid2, arready2, rvalid2;
    wire [1:0] bresp1, rresp1, bresp2, rresp2;
    wire [31:0] rdata1, rdata2;
    // Each slice answers only for its own decoded windows (others 0).
    assign awready = awready1 | awready2;
    assign wready = wready1 | wready2;
    assign bvalid = bvalid1 | bvalid2;
    assign bresp = bresp1 | bresp2;
    assign arready = arready1 | arready2;
    assign rvalid = rvalid1 | rvalid2;
    assign rresp = rresp1 | rresp2;
    assign rdata = rdata1 | rdata2;

    swd_pin_router_site_slice #(.SITE(1)) u_s1 (
        .clk(clk), .rst_n(rst_n), .awaddr(awaddr), .awvalid(awvalid),
        .awready(awready1), .wdata(wdata), .wstrb(wstrb), .wvalid(wvalid),
        .wready(wready1), .bresp(bresp1), .bvalid(bvalid1), .bready(bready),
        .araddr(araddr), .arvalid(arvalid), .arready(arready1), .rdata(rdata1),
        .rresp(rresp1), .rvalid(rvalid1), .rready(rready),
        .permit_i(permit1_i), .fault_i(fault1_i), .pads(pads1),
        .drive(s1_drive), .native_lock(s1_native_lock), .swd_owned(s1_swd_owned));
    swd_pin_router_site_slice #(.SITE(2)) u_s2 (
        .clk(clk), .rst_n(rst_n), .awaddr(awaddr), .awvalid(awvalid),
        .awready(awready2), .wdata(wdata), .wstrb(wstrb), .wvalid(wvalid),
        .wready(wready2), .bresp(bresp2), .bvalid(bvalid2), .bready(bready),
        .araddr(araddr), .arvalid(arvalid), .arready(arready2), .rdata(rdata2),
        .rresp(rresp2), .rvalid(rvalid2), .rready(rready),
        .permit_i(permit2_i), .fault_i(fault2_i), .pads(pads2),
        .drive(s2_drive), .native_lock(s2_native_lock), .swd_owned(s2_swd_owned));

    // Verification-only rule checker on the Site 2 SWD engine.
    plasma_swd_site_checks u_checks (
        .clk(clk), .rst_n(rst_n),
        .mode_q(u_s2.u_swd.mode_q), .normal_enable_q(u_s2.u_swd.normal_enable_q),
        .fault_q(u_s2.u_swd.fault_q), .idle_cycles_q(u_s2.u_swd.idle_cycles_q),
        .half_q(u_s2.u_swd.half_q), .cmd_level_q(u_s2.u_swd.cmd_level_q),
        .resp_level_q(u_s2.u_swd.resp_level_q), .cmd_enqueue(u_s2.u_swd.cmd_enqueue),
        .cmd_dequeue(u_s2.u_swd.cmd_dequeue), .cmd_flush(u_s2.u_swd.cmd_flush),
        .resp_enqueue(u_s2.u_swd.resp_enqueue), .resp_dequeue(u_s2.u_swd.resp_dequeue),
        .data_w(u_s2.u_swd.data_w), .active_tag(u_s2.u_swd.active_tag),
        .resp_head(u_s2.u_swd.resp_head), .drive_clk(u_s2.u_swd.drive_clk),
        .drive_oe(u_s2.u_swd.drive_oe),
        .busy(u_s2.u_swd.u_transaction.busy),
        .resp_valid(u_s2.u_swd.u_transaction.resp_valid),
        .resp_ready(u_s2.u_swd.u_transaction.resp_ready),
        .cmd_ready(u_s2.u_swd.u_transaction.cmd_ready),
        .resp_status(u_s2.u_swd.u_transaction.resp_status),
        .resp_ack(u_s2.u_swd.u_transaction.resp_ack),
        .resp_rdata(u_s2.u_swd.u_transaction.resp_rdata),
        .resp_data_valid(u_s2.u_swd.u_transaction.resp_data_valid),
        .resp_attempts(u_s2.u_swd.u_transaction.resp_attempts),
        .cmd_idle_cycles(u_s2.u_swd.u_transaction.cmd_idle_cycles),
        .cmd_half_period(u_s2.u_swd.u_transaction.cmd_half_period),
        .phase(u_s2.u_swd.u_transaction.phase),
        .engine_idle_q(u_s2.u_swd.u_transaction.idle_q),
        .engine_half_q(u_s2.u_swd.u_transaction.half_q),
        .elapsed(u_s2.u_swd.u_transaction.elapsed),
        .timeout_q(u_s2.u_swd.u_transaction.timeout_q),
        .swclk(u_s2.u_swd.u_transaction.swclk),
        .swdio_oe(u_s2.u_swd.u_transaction.swdio_oe),
        .swdio_out(u_s2.u_swd.u_transaction.swdio_out)
    );
endmodule

// One Site of the Universal Image chain behind its two decoded windows.
module swd_pin_router_site_slice #(parameter int SITE = 1) (
    input wire clk, rst_n,
    input wire [31:0] awaddr,
    input wire awvalid,
    output wire awready,
    input wire [31:0] wdata,
    input wire [3:0] wstrb,
    input wire wvalid,
    output wire wready,
    output wire [1:0] bresp,
    output wire bvalid,
    input wire bready,
    input wire [31:0] araddr,
    input wire arvalid,
    output wire arready,
    output wire [31:0] rdata,
    output wire [1:0] rresp,
    output wire rvalid,
    input wire rready,
    input wire permit_i, fault_i,
    inout wire [11:0] pads,
    output wire [11:0] drive,
    output wire native_lock,
    output wire swd_owned
);
    localparam logic [31:0] SWD_BASE = SITE == 1 ? 32'h43C01000 : 32'h43C02000;
    localparam logic [15:0] PR_PAGE = SITE == 1 ? 16'h4340 : 16'h4341;
    // Test-only one-hot decode (stands in for the AMD AXI Interconnect).
    wire w_swd = awaddr[31:12] == SWD_BASE[31:12];
    wire w_pr = awaddr[31:16] == PR_PAGE;
    wire r_swd = araddr[31:12] == SWD_BASE[31:12];
    wire r_pr = araddr[31:16] == PR_PAGE;
    wire sw_awready, sw_wready, sw_bvalid, sw_arready, sw_rvalid;
    wire pr_awready, pr_wready, pr_bvalid, pr_arready, pr_rvalid;
    wire [1:0] sw_bresp, sw_rresp, pr_bresp, pr_rresp;
    wire [31:0] sw_rdata, pr_rdata;
    assign awready = (w_swd & sw_awready) | (w_pr & pr_awready);
    assign wready = (w_swd & sw_wready) | (w_pr & pr_wready);
    assign bvalid = (w_swd & sw_bvalid) | (w_pr & pr_bvalid);
    assign bresp = ({2{w_swd}} & sw_bresp) | ({2{w_pr}} & pr_bresp);
    assign arready = (r_swd & sw_arready) | (r_pr & pr_arready);
    assign rvalid = (r_swd & sw_rvalid) | (r_pr & pr_rvalid);
    assign rresp = ({2{r_swd}} & sw_rresp) | ({2{r_pr}} & pr_rresp);
    assign rdata = ({32{r_swd}} & sw_rdata) | ({32{r_pr}} & pr_rdata);

    wire swclk_o, swclk_oe, swdio_o, swdio_oe, swdio_i, unused_irq, unused_pr_irq;
    wire [11:0] engine_out, engine_oe, engine_in, pad_out, pad_oe, pad_in;
    wire permit, fault;
    plasma_swd_site_axi_core #(.SITE_ID(SITE), .SITE_BASE_ADDRESS(SWD_BASE)) u_swd (
        .s_axi_aclk(clk), .s_axi_aresetn(rst_n),
        .s_axi_awaddr(awaddr), .s_axi_awprot(3'b000),
        .s_axi_awvalid(awvalid & w_swd), .s_axi_awready(sw_awready),
        .s_axi_wdata(wdata), .s_axi_wstrb(wstrb),
        .s_axi_wvalid(wvalid & w_swd), .s_axi_wready(sw_wready),
        .s_axi_bresp(sw_bresp), .s_axi_bvalid(sw_bvalid), .s_axi_bready(bready & w_swd),
        .s_axi_araddr(araddr), .s_axi_arprot(3'b000),
        .s_axi_arvalid(arvalid & r_swd), .s_axi_arready(sw_arready),
        .s_axi_rdata(sw_rdata), .s_axi_rresp(sw_rresp),
        .s_axi_rvalid(sw_rvalid), .s_axi_rready(rready & r_swd),
        .swclk_o(swclk_o), .swclk_oe(swclk_oe), .swdio_o(swdio_o),
        .swdio_oe(swdio_oe), .swdio_i(swdio_i), .site_owned(swd_owned),
        .site_irq(unused_irq)
    );
    site_native_signals u_adapt (
        .swclk(swclk_o), .swdio_o(swdio_o), .swdio_oe(swdio_oe),
        .swclk_oe(swclk_oe), .swdio_i(swdio_i),
        .uart_tx(1'b1), .uart_rts_n(1'b1), .uart_rx(), .uart_cts_n(),
        .spi_sck_o(1'b0), .spi_sck_t(1'b1), .spi_mosi_o(1'b0),
        .spi_mosi_t(1'b1), .spi_cs_o(1'b0), .spi_cs_t(1'b1),
        .spi_miso_i(), .spi_mosi_i(),
        .iic_scl_o(1'b0), .iic_scl_t(1'b1), .iic_sda_o(1'b0),
        .iic_sda_t(1'b1), .iic_scl_i(), .iic_sda_i(),
        .engine_in(engine_in), .engine_out(engine_out), .engine_oe(engine_oe)
    );
    site_pin_axi_bd u_router (
        .s_axi_aclk(clk), .s_axi_aresetn(rst_n),
        .s_axi_awaddr(awaddr[15:0]), .s_axi_awvalid(awvalid & w_pr),
        .s_axi_awready(pr_awready), .s_axi_wdata(wdata),
        .s_axi_wstrb(wstrb), .s_axi_wvalid(wvalid & w_pr),
        .s_axi_wready(pr_wready), .s_axi_bresp(pr_bresp),
        .s_axi_bvalid(pr_bvalid), .s_axi_bready(bready & w_pr),
        .s_axi_araddr(araddr[15:0]), .s_axi_arvalid(arvalid & r_pr),
        .s_axi_arready(pr_arready), .s_axi_rdata(pr_rdata),
        .s_axi_rresp(pr_rresp), .s_axi_rvalid(pr_rvalid),
        .s_axi_rready(rready & r_pr),
        .s_axi_awprot(3'b000), .s_axi_arprot(3'b000),
        .permit(permit), .fault(fault), .swd_owned(swd_owned),
        .engine_out(engine_out), .engine_oe(engine_oe), .pad_in(pad_in),
        .pad_out(pad_out), .pad_oe(pad_oe), .engine_in(engine_in),
        .irq(unused_pr_irq)
    );
    site_pad_guard u_pads (
        .clk(clk), .rst_n(rst_n), .permit_i(permit_i), .fault_i(fault_i),
        .pad_out(pad_out), .pad_oe(pad_oe), .pad_in(pad_in),
        .permit(permit), .fault(fault), .pads(pads)
    );
    // The IOBUF output enable exactly as site_pad_guard computes T (inverted).
    assign drive = pad_oe & {12{rst_n & permit_i & ~fault_i & permit}};
    assign native_lock = u_router.native_lock;
endmodule
