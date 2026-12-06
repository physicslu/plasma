// IP-4A.1 engineering candidate, not connected to the live Site fabric.
// All controls synchronous to clk_100m. quiescent must be established by
// the caller (no route/lease, no outstanding SPI AXI transfer, controller idle).
// A new divisor commits only at the end of a complete HIGH half-period.
// No combinational clock gating; an appropriate clock buffer is required
// when ref_clk_o is connected to native AMD IP.
module spi_clock_divider (
    input logic clk_100m, rst_n,
    input logic quiescent,
    input logic request_valid,
    input logic [31:0] request_div,
    output logic [15:0] active_div,
    output logic pending, denied,
    output logic ref_clk_o
);
    localparam logic [15:0] RESET_DIV = 16'd32;
    localparam logic [31:0] MAX_DIV = 32'd250;
    logic [15:0] count, next_div;
    always_ff @(posedge clk_100m) begin
        if (!rst_n) begin
            active_div <= RESET_DIV;
            next_div <= RESET_DIV;
            count <= 0;
            ref_clk_o <= 0;
            pending <= 0;
            denied <= 0;
        end else begin
            // Cancel a pending update if the caller loses quiescence.
            if (pending && !quiescent) begin
                pending <= 0;
                denied <= 1;
            end
            if (count == active_div - 16'd1) begin
                count <= 0;
                ref_clk_o <= ~ref_clk_o;
                if (ref_clk_o && pending && quiescent) begin
                    active_div <= next_div;
                    pending <= 0;
                end
            end else begin
                count <= count + 16'd1;
            end
            if (request_valid) begin
                if (!quiescent || pending || request_div == 0 ||
                    request_div > MAX_DIV) begin
                    denied <= 1;
                end else begin
                    next_div <= request_div[15:0];
                    pending <= 1;
                    denied <= 0;
                end
            end
        end
    end
endmodule
