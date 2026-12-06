// IP-4A.1: observe actual upstream AXI4-Lite handshakes and idle readback.
// A new native transaction makes quiescent false before the divider commits.
// This is not a SPI master and does not infer idle from TX_EMPTY alone.
// One write (independent AW/W) OR one read in flight; the upstream AXI
// interconnect supplies full addresses. Never terminate an accepted request.
module spi_clock_bus_guard (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME aclk, ASSOCIATED_BUSIF S_AXI:M_AXI, ASSOCIATED_RESET aresetn, FREQ_HZ 100000000" *)
    input wire aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME aresetn, POLARITY ACTIVE_LOW" *)
    input wire aresetn,
    input wire site_idle,
    input wire spi_irq_async,
    output wire spi_irq_sync,
    output wire quiescent,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWADDR" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME S_AXI, PROTOCOL AXI4LITE, DATA_WIDTH 32, ADDR_WIDTH 32, FREQ_HZ 100000000" *)
    input wire [31:0] s_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWPROT" *)
    input wire [2:0] s_axi_awprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWVALID" *)
    input wire s_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWREADY" *)
    output wire s_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WDATA" *)
    input wire [31:0] s_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WSTRB" *)
    input wire [3:0] s_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WVALID" *)
    input wire s_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WREADY" *)
    output wire s_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BRESP" *)
    output wire [1:0] s_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BVALID" *)
    output wire s_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BREADY" *)
    input wire s_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARADDR" *)
    input wire [31:0] s_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARPROT" *)
    input wire [2:0] s_axi_arprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARVALID" *)
    input wire s_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARREADY" *)
    output wire s_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RDATA" *)
    output wire [31:0] s_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RRESP" *)
    output wire [1:0] s_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RVALID" *)
    output wire s_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RREADY" *)
    input wire s_axi_rready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWADDR" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME M_AXI, PROTOCOL AXI4LITE, DATA_WIDTH 32, ADDR_WIDTH 32, FREQ_HZ 100000000" *)
    output wire [31:0] m_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWPROT" *)
    output wire [2:0] m_axi_awprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWVALID" *)
    output wire m_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWREADY" *)
    input wire m_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WDATA" *)
    output wire [31:0] m_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WSTRB" *)
    output wire [3:0] m_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WVALID" *)
    output wire m_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WREADY" *)
    input wire m_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BRESP" *)
    input wire [1:0] m_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BVALID" *)
    input wire m_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BREADY" *)
    output wire m_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARADDR" *)
    output wire [31:0] m_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARPROT" *)
    output wire [2:0] m_axi_arprot,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARVALID" *)
    output wire m_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARREADY" *)
    input wire m_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RDATA" *)
    input wire [31:0] m_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RRESP" *)
    input wire [1:0] m_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RVALID" *)
    input wire m_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RREADY" *)
    output wire m_axi_rready
);
    // Native IP interrupt is level-sensitive; synchronize into fixed INTC domain.
    (* ASYNC_REG = "TRUE" *) logic [1:0] irq_sync;
    always_ff @(posedge aclk) begin
        if (!aresetn) irq_sync <= 0;
        else irq_sync <= {irq_sync[0], spi_irq_async};
    end
    assign spi_irq_sync = irq_sync[1];
    logic aw_seen, w_seen, rd_pending;
    logic [15:0] read_offset;
    logic cr_disabled, ss_inactive, fifo_empty;
    // Write channels have priority only when starting a new transaction.
    // A partially accepted write can always complete its remaining channel.
    wire allow_write = aresetn && !rd_pending;
    wire allow_read = aresetn && !rd_pending && !aw_seen && !w_seen &&
                      !s_axi_awvalid && !s_axi_wvalid;
    assign m_axi_awvalid = s_axi_awvalid && allow_write && !aw_seen;
    assign s_axi_awready = m_axi_awready && allow_write && !aw_seen;
    assign m_axi_wvalid = s_axi_wvalid && allow_write && !w_seen;
    assign s_axi_wready = m_axi_wready && allow_write && !w_seen;
    assign m_axi_arvalid = s_axi_arvalid && allow_read;
    assign s_axi_arready = m_axi_arready && allow_read;
    assign m_axi_awaddr = s_axi_awaddr;
    assign m_axi_awprot = s_axi_awprot;
    assign m_axi_wdata = s_axi_wdata;
    assign m_axi_wstrb = s_axi_wstrb;
    assign s_axi_bresp = m_axi_bresp;
    assign s_axi_bvalid = m_axi_bvalid;
    assign m_axi_bready = s_axi_bready;
    assign m_axi_araddr = s_axi_araddr;
    assign m_axi_arprot = s_axi_arprot;
    assign s_axi_rdata = m_axi_rdata;
    assign s_axi_rresp = m_axi_rresp;
    assign s_axi_rvalid = m_axi_rvalid;
    assign m_axi_rready = s_axi_rready;
    wire aw_fire = s_axi_awvalid && s_axi_awready;
    wire w_fire = s_axi_wvalid && s_axi_wready;
    wire ar_fire = s_axi_arvalid && s_axi_arready;
    wire b_fire = s_axi_bvalid && s_axi_bready;
    wire r_fire = s_axi_rvalid && s_axi_rready;
    // The divider samples this in the SAME clock domain. A newly asserted
    // native VALID cancels an in-flight divider request before commit.
    assign quiescent = aresetn && site_idle && cr_disabled && ss_inactive &&
                       fifo_empty && !aw_seen && !w_seen && !rd_pending &&
                       !s_axi_awvalid && !s_axi_wvalid && !s_axi_arvalid &&
                       !s_axi_bvalid && !s_axi_rvalid;
    always_ff @(posedge aclk) begin
        if (!aresetn) begin
            aw_seen <= 0; w_seen <= 0; rd_pending <= 0;
            read_offset <= 0;
            cr_disabled <= 0; ss_inactive <= 0; fifo_empty <= 0;
        end else begin
            if (aw_fire) aw_seen <= 1;
            if (w_fire) w_seen <= 1;
            // Invalidate all prior proof as soon as either write half is
            // accepted, regardless of address or eventual response.
            if (aw_fire || w_fire) begin
                cr_disabled <= 0; ss_inactive <= 0; fifo_empty <= 0;
            end
            if (b_fire) begin aw_seen <= 0; w_seen <= 0; end
            if (ar_fire) begin
                rd_pending <= 1;
                read_offset <= s_axi_araddr[15:0];
                if (s_axi_araddr[15:0] == 16'h006c) fifo_empty <= 0;
            end
            if (r_fire) begin
                rd_pending <= 0;
                case (read_offset)
                    // Require disabled, not just inhibited. TX_EMPTY can
                    // precede completion of the final serial shift.
                    16'h0060: cr_disabled <= (s_axi_rresp == 0 && !s_axi_rdata[1]);
                    16'h0070: ss_inactive <= (s_axi_rresp == 0 && s_axi_rdata[0]);
                    16'h0064: fifo_empty <= (s_axi_rresp == 0 &&
                                              (s_axi_rdata & 32'h1f) == 32'h05);
                    default: ;
                endcase
            end
            // Loss of Site idle alone prevents commit. Fresh SPI readback
            // remains required after every write, including cleanup.
        end
    end
endmodule
