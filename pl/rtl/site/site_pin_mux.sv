// Single-Site routing reference. All control and engine signals are in clk domain.
// External asynchronous pad inputs go directly to protocol PHYs; GPIO has a
// separate synchronizer. No AXI or board pin assignment is implied here.
module site_pin_mux #(
    parameter bit ENABLE_SWD = 1'b1,
    parameter bit ENABLE_UART = 1'b1,
    parameter bit ENABLE_SPI = 1'b1,
    parameter bit ENABLE_IIC = 1'b1,
    parameter bit SAMPLE_SPI_OE = 1'b0
) (
    input  logic clk,
    input  logic rst_n,
    input  logic permit,
    input  logic fault,
    input  logic site_busy,
    input  logic commit,
    input  logic [47:0] route_shadow,
    input  logic [11:0] gpio_out,
    input  logic [11:0] gpio_dir,
    input  logic [11:0] gpio_od,
    input  logic [11:0] engine_out,
    input  logic [11:0] engine_oe,
    input  logic [11:0] pad_in,
    output logic [11:0] pad_out,
    output logic [11:0] pad_oe,
    output logic [11:0] pad_oe_status,
    output logic [11:0] engine_in,
    output logic [11:0] gpio_in,
    output logic [47:0] route_active,
    output logic commit_ok,
    output logic commit_error,
    output logic route_busy,
    output logic route_configured
);
    // 0=disabled, 1=GPIO, 2..13=unique engine endpoint, 14..15=invalid.
    // Endpoint 0/1 SWD; 2..5 UART TX/RX/RTS/CTS; 6..9 SPI SCK/MOSI/MISO/CS;
    // 10/11 I2C SCL/SDA. Native engine OE is honored only for output endpoints.
    localparam logic [11:0] INPUT_ONLY = 12'b000100101000;
    localparam logic [11:0] ENABLED_ENDPOINTS = {{2{ENABLE_IIC}}, {4{ENABLE_SPI}},
                                                    {4{ENABLE_UART}}, {2{ENABLE_SWD}}};
    logic [47:0] pending_q;
    logic configured_q;
    logic legal;
    logic [11:0] seen;
    logic [11:0] gpio_meta_q;
    logic [3:0] selector;
    logic [3:0] endpoint;
    typedef enum logic [1:0] {IDLE, BREAK, APPLY} state_e;
    state_e state_q;

    // Only the SPI diagnostic copy crosses the variable-clock boundary.
    // Capture the endpoint levels before the pad-dependent combinational
    // routing network. No synchronization delay in actual pad actuation.
    // MISO (endpoint 8) is input-only; sample SCK/MOSI/CS exclusively.
    logic [2:0] spi_oe_status;
    generate if (SAMPLE_SPI_OE && ENABLE_SPI) begin : g_spi_oe_status
        (* ASYNC_REG = "TRUE" *) logic [2:0] oe_meta, oe_sync;
        always_ff @(posedge clk) begin
            if (!rst_n) begin oe_meta <= 0; oe_sync <= 0; end
            else begin oe_meta <= {engine_oe[9], engine_oe[7:6]}; oe_sync <= oe_meta; end
        end
        assign spi_oe_status = oe_sync;
    end else begin : g_spi_oe_direct
        assign spi_oe_status = {engine_oe[9], engine_oe[7:6]};
    end endgenerate

    assign route_busy = state_q != IDLE;
    assign route_configured = configured_q;
    always_comb begin
        legal = 1'b1;
        seen = '0;
        for (int p = 0; p < 12; p++) begin
            if (route_shadow[4*p +: 4] > 4'd13)
                legal = 1'b0;
            else if (route_shadow[4*p +: 4] >= 4'd2) begin
                if (!ENABLED_ENDPOINTS[route_shadow[4*p +: 4]-4'd2] ||
                    seen[route_shadow[4*p +: 4]-4'd2])
                    legal = 1'b0;
                seen[route_shadow[4*p +: 4]-4'd2] = 1'b1;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            state_q <= IDLE;
            pending_q <= '0;
            route_active <= '0;
            configured_q <= 1'b0;
            commit_ok <= 1'b0;
            commit_error <= 1'b0;
            gpio_meta_q <= '0;
            gpio_in <= '0;
        end else begin
            gpio_meta_q <= pad_in;
            gpio_in <= gpio_meta_q;
            commit_ok <= 1'b0;
            commit_error <= 1'b0;
            if (fault || !permit) begin
                state_q <= IDLE;
                configured_q <= 1'b0;
                route_active <= '0;
                pending_q <= '0;
                commit_error <= commit || route_busy;
            end else begin
                case (state_q)
                    // pending_q is only consumed in BREAK, which is entered
                    // solely from IDLE on an accepted commit; tracking the
                    // shadow throughout IDLE captures the identical value and
                    // keeps site_busy/legality off its 48-bit enable (timing).
                    IDLE: begin
                        pending_q <= route_shadow;
                        if (commit) begin
                            if (!legal || site_busy)
                                commit_error <= 1'b1;
                            else
                                state_q <= BREAK;
                        end
                    end
                    BREAK: begin
                        if (commit || site_busy) begin
                            state_q <= IDLE;
                            configured_q <= 1'b0;
                            route_active <= '0;
                            commit_error <= 1'b1;
                        end else begin
                            route_active <= pending_q;
                            state_q <= APPLY;
                        end
                    end
                    APPLY: begin
                        state_q <= IDLE;
                        if (commit || site_busy) begin
                            configured_q <= 1'b0;
                            route_active <= '0;
                            commit_error <= 1'b1;
                        end else begin
                            configured_q <= 1'b1;
                            commit_ok <= 1'b1;
                        end
                    end
                    default: begin
                        state_q <= IDLE;
                        configured_q <= 1'b0;
                        route_active <= '0;
                        commit_error <= 1'b1;
                    end
                endcase
            end
        end
    end

    // Share the non-SPI drive decode between physical and diagnostic OE.
    // The SPI terms use only three exact selectors and never feed the
    // common decode. Keep physical OE independent of the sampled copy.
    wire [11:0] common_oe = engine_oe & ENABLED_ENDPOINTS & ~INPUT_ONLY &
                           12'b110000111111 & ~{engine_out[11:10],10'b0};
    wire [15:0] common_route_oe = {2'b0,common_oe,2'b0};
    wire route_safe = rst_n && permit && !fault && configured_q && !route_busy;
    always_comb begin
        pad_out = '0;
        engine_in = '1;
        selector = '0;
        endpoint = '0;
        for (int p = 0; p < 12; p++) begin
            selector = route_active[4*p +: 4];
            if (route_safe) begin
                if (selector == 4'd1)
                    pad_out[p] = gpio_od[p] ? 1'b0 : gpio_out[p];
                else if (selector >= 4'd2 && selector <= 4'd13) begin
                    endpoint = selector - 4'd2;
                    if (ENABLED_ENDPOINTS[endpoint]) engine_in[endpoint] = pad_in[p];
                    if (ENABLED_ENDPOINTS[endpoint] && endpoint < 4'd10 &&
                        !INPUT_ONLY[endpoint]) pad_out[p] = engine_out[endpoint];
                end
            end
        end
    end
    for (genvar p = 0; p < 12; p++) begin : g_pad_oe
        wire [3:0] sel = route_active[4*p +: 4];
        wire common_drive = common_route_oe[sel] ||
                            (sel == 4'd1 && gpio_dir[p] && !(gpio_od[p] && gpio_out[p]));
        wire sck = ENABLE_SPI && sel == 4'd8;
        wire mosi = ENABLE_SPI && sel == 4'd9;
        wire cs = ENABLE_SPI && sel == 4'd11;
        assign pad_oe[p] = route_safe && (common_drive ||
                           (sck && engine_oe[6]) || (mosi && engine_oe[7]) ||
                           (cs && engine_oe[9]));
        assign pad_oe_status[p] = route_safe && (common_drive ||
                           (sck && spi_oe_status[0]) || (mosi && spi_oe_status[1]) ||
                           (cs && spi_oe_status[2]));
    end

endmodule
