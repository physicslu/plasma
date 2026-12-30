// Test-only: eight independent ABI-v5 Sites, each with its own AXI port, FIFO,
// engine, pad and checker. Every instance uses the Site 2 window of
// swd_c_core_site_tb, because the production C core knows Sites 1 and 2 only.
`timescale 1ns/1ps
module swd_eight_site_tb;
    for (genvar s = 0; s < 8; s = s + 1) begin : g_site
        logic clk, rst_n;
        logic [31:0] awaddr, wdata, araddr;
        logic [2:0] awprot, arprot;
        logic [3:0] wstrb;
        logic awvalid, wvalid, bready, arvalid, rready, target_oe, target_out;
        wire awready, wready, bvalid, arready, rvalid;
        wire swclk_io, swdio_line, site_irq;
        wire [1:0] bresp, rresp;
        wire [31:0] rdata;
        swd_c_core_site_tb u_tb (.*);
    end
endmodule
