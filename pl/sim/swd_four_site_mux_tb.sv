// Host-only four independent SWD AXI slaves and four actual route cores.
// Native UART/SPI/IIC and board pads are not instantiated; no crossbar.
module swd_four_site_mux_tb (
    input wire clk, rst_n,
    input wire [127:0] awaddr,
    input wire [11:0] awprot,
    input wire [3:0] awvalid,
    output wire [3:0] awready,
    input wire [127:0] wdata,
    input wire [15:0] wstrb,
    input wire [3:0] wvalid,
    output wire [3:0] wready,
    output wire [7:0] bresp,
    output wire [3:0] bvalid,
    input wire [3:0] bready,
    input wire [127:0] araddr,
    input wire [11:0] arprot,
    input wire [3:0] arvalid,
    output wire [3:0] arready,
    output wire [127:0] rdata,
    output wire [7:0] rresp,
    output wire [3:0] rvalid,
    input wire [3:0] rready,
    input wire [3:0] permit, fault, route_commit,
    input wire [191:0] route_shadow,
    input wire [47:0] pad_in,
    output wire [47:0] pad_out, pad_oe,
    output wire [3:0] site_owned, route_done, route_error, route_busy,
    output wire [191:0] route_active,
    output wire [3:0] site_irq
);
    for(genvar s=0; s<4; s=s+1) begin : g_sites
        wire swclk_o, swclk_oe, swdio_o, swdio_oe;
        wire [11:0] engine_in;
        plasma_swd_site_axi_core #(
            .SITE_ID(s+1),
            .SITE_BASE_ADDRESS(s==0 ? 32'h43C01000 : s==1 ? 32'h43C02000 : s==2 ? 32'h43C04000 : 32'h43C05000)
        ) u_site (
            .s_axi_aclk(clk), .s_axi_aresetn(rst_n),
            .s_axi_awaddr(awaddr[s*32 +: 32]),
            .s_axi_awprot(awprot[s*3 +: 3]),
            .s_axi_awvalid(awvalid[s]), .s_axi_awready(awready[s]),
            .s_axi_wdata(wdata[s*32 +: 32]),
            .s_axi_wstrb(wstrb[s*4 +: 4]),
            .s_axi_wvalid(wvalid[s]), .s_axi_wready(wready[s]),
            .s_axi_bresp(bresp[s*2 +: 2]), .s_axi_bvalid(bvalid[s]),
            .s_axi_bready(bready[s]),
            .s_axi_araddr(araddr[s*32 +: 32]),
            .s_axi_arprot(arprot[s*3 +: 3]),
            .s_axi_arvalid(arvalid[s]), .s_axi_arready(arready[s]),
            .s_axi_rdata(rdata[s*32 +: 32]),
            .s_axi_rresp(rresp[s*2 +: 2]),
            .s_axi_rvalid(rvalid[s]), .s_axi_rready(rready[s]),
            .swclk_o(swclk_o), .swclk_oe(swclk_oe),
            .swdio_o(swdio_o), .swdio_oe(swdio_oe), .swdio_i(engine_in[1]),
            .site_owned(site_owned[s]),
            .site_irq(site_irq[s])
        );
        site_pin_mux u_mux (
            .clk(clk), .rst_n(rst_n), .permit(permit[s]), .fault(fault[s]),
            .site_busy(site_owned[s]), .commit(route_commit[s]),
            .route_shadow(route_shadow[s*48 +: 48]),
            .gpio_out(12'h0), .gpio_dir(12'h0), .gpio_od(12'h0),
            .engine_out({10'h0,swdio_o,swclk_o}),
            .engine_oe({10'h0,swdio_oe,swclk_oe}),
            .pad_in(pad_in[s*12 +: 12]), .pad_out(pad_out[s*12 +: 12]),
            .pad_oe(pad_oe[s*12 +: 12]), .engine_in(engine_in), .gpio_in(),
            .route_active(route_active[s*48 +: 48]), .commit_ok(route_done[s]),
            .commit_error(route_error[s]), .route_busy(route_busy[s])
        );
    end
endmodule
