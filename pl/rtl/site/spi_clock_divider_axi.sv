// Isolated IP-4A.1 PoC register interface. Not in any product image.
// quiescent is a trusted synchronous input in this test harness only.
module spi_clock_divider_axi #(
    parameter logic [31:0] AXI_BASE_ADDRESS = 32'h00000000,
    parameter bit CLOCK_BUFFER = 1'b1
) (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 s_axi_aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME s_axi_aclk, ASSOCIATED_BUSIF S_AXI, ASSOCIATED_RESET s_axi_aresetn, FREQ_HZ 100000000" *)
    input  logic        s_axi_aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 s_axi_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME s_axi_aresetn, POLARITY ACTIVE_LOW" *)
    input  logic        s_axi_aresetn,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWADDR" *)
    input  logic [31:0] s_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWPROT" *)
    input  logic [2:0]  s_axi_awprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWVALID" *)
    input  logic        s_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWREADY" *)
    output logic        s_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WDATA" *)
    input  logic [31:0] s_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WSTRB" *)
    input  logic [3:0]  s_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WVALID" *)
    input  logic        s_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WREADY" *)
    output logic        s_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BRESP" *)
    output logic [1:0]  s_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BVALID" *)
    output logic        s_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BREADY" *)
    input  logic        s_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARADDR" *)
    input  logic [31:0] s_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARPROT" *)
    input  logic [2:0]  s_axi_arprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARVALID" *)
    input  logic        s_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARREADY" *)
    output logic        s_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RDATA" *)
    output logic [31:0] s_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RRESP" *)
    output logic [1:0]  s_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RVALID" *)
    output logic        s_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RREADY" *)
    input  logic        s_axi_rready,
    input logic quiescent,
    output wire clock_pending,
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 ref_clk CLK" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME ref_clk, FREQ_HZ 50000000, ASSOCIATED_RESET local_resetn" *)
    output wire ref_clk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 local_resetn RST" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME local_resetn, POLARITY ACTIVE_LOW" *)
    output wire local_resetn
);
    localparam logic [1:0] OKAY=2'b00, SLVERR=2'b10;
    logic aw_pending, w_pending;
    logic [31:0] aw_addr_q, w_data_q;
    logic [3:0] w_strb_q;
    wire accept_aw = s_axi_awvalid && s_axi_awready;
    wire accept_w = s_axi_wvalid && s_axi_wready;
    wire accept_ar = s_axi_arvalid && s_axi_arready;
    wire [31:0] write_addr = accept_aw ? s_axi_awaddr : aw_addr_q;
    wire [31:0] write_data = accept_w ? s_axi_wdata : w_data_q;
    wire [3:0] write_strb = accept_w ? s_axi_wstrb : w_strb_q;
    wire write_fire = !s_axi_bvalid && (aw_pending || accept_aw) && (w_pending || accept_w);
    wire request_valid = write_fire && write_addr == AXI_BASE_ADDRESS + 32'h0c && write_strb == 4'hf;
    wire [15:0] active_div;
    wire pending, denied, unbuffered_ref;
    assign clock_pending = pending;
    spi_clock_divider core (
        .clk_100m(s_axi_aclk), .rst_n(s_axi_aresetn), .quiescent(quiescent),
        .request_valid(request_valid), .request_div(write_data),
        .active_div(active_div), .pending(pending), .denied(denied),
        .ref_clk_o(unbuffered_ref)
    );
    generate if (CLOCK_BUFFER) begin : g_buffer
        BUFG clk_buffer (.I(unbuffered_ref), .O(ref_clk));
    end else begin : g_host
        assign ref_clk = unbuffered_ref;
    end endgenerate
    (* ASYNC_REG = "TRUE" *) logic [3:0] reset_sync;
    always_ff @(posedge ref_clk or negedge s_axi_aresetn) begin
        if (!s_axi_aresetn) reset_sync <= 0;
        else reset_sync <= {reset_sync[2:0], 1'b1};
    end
    assign local_resetn = reset_sync[3];
    assign s_axi_awready = s_axi_aresetn && !aw_pending && !s_axi_bvalid;
    assign s_axi_wready = s_axi_aresetn && !w_pending && !s_axi_bvalid;
    assign s_axi_arready = s_axi_aresetn && !s_axi_rvalid;
    /* verilator lint_off UNUSED */
    wire [5:0] unused_protection = {s_axi_awprot, s_axi_arprot};
    /* verilator lint_on UNUSED */
    always_ff @(posedge s_axi_aclk) begin
        if (!s_axi_aresetn) begin
            aw_pending <= 0; w_pending <= 0;
            aw_addr_q <= 0; w_data_q <= 0; w_strb_q <= 0;
            s_axi_bresp <= OKAY; s_axi_bvalid <= 0;
            s_axi_rdata <= 0; s_axi_rresp <= OKAY; s_axi_rvalid <= 0;
        end else begin
            if (s_axi_bvalid && s_axi_bready) s_axi_bvalid <= 0;
            if (accept_aw) begin aw_pending <= 1; aw_addr_q <= s_axi_awaddr; end
            if (accept_w) begin w_pending <= 1; w_data_q <= s_axi_wdata; w_strb_q <= s_axi_wstrb; end
            if (write_fire) begin
                aw_pending <= 0; w_pending <= 0; s_axi_bvalid <= 1;
                // Dynamic refusal is reported in STATUS, not a CPU bus fault.
                s_axi_bresp <= request_valid ? OKAY : SLVERR;
            end
            if (s_axi_rvalid && s_axi_rready) s_axi_rvalid <= 0;
            if (accept_ar) begin
                s_axi_rvalid <= 1; s_axi_rresp <= OKAY;
                case (s_axi_araddr)
                    AXI_BASE_ADDRESS + 32'h00: s_axi_rdata <= 32'h53434431; // SCD1
                    AXI_BASE_ADDRESS + 32'h04: s_axi_rdata <= 32'h00010000;
                    AXI_BASE_ADDRESS + 32'h08: s_axi_rdata <= {16'h0, active_div};
                    AXI_BASE_ADDRESS + 32'h10: s_axi_rdata <= {29'h0, quiescent, denied, pending};
                    default: begin s_axi_rdata <= 0; s_axi_rresp <= SLVERR; end
                endcase
            end
        end
    end
endmodule
