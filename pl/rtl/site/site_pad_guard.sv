// Board IOBUF boundary. Permit loss / fault immediately releases all pads;
// a two-clock recovery interval forces the synchronous route FSM to clear.
module site_pad_guard (
    input logic clk, rst_n,
    input logic permit_i, fault_i,
    input logic [11:0] pad_out, pad_oe,
    output wire [11:0] pad_in,
    output logic permit, fault,
    inout wire [11:0] pads
);
    wire safe_raw = rst_n && permit_i && !fault_i;
    (* ASYNC_REG = "TRUE" *) logic [1:0] safe_q;
    always_ff @(posedge clk or negedge safe_raw) begin
        if (!safe_raw) safe_q <= 2'b00;
        else safe_q <= {safe_q[0],1'b1};
    end
    assign permit = safe_q[1];
    assign fault = !safe_q[1];
    for (genvar p=0; p<12; p++) begin : g_pad
        IOBUF u_pad (.I(pad_out[p]), .T(!(pad_oe[p] && safe_raw && permit)),
                     .O(pad_in[p]), .IO(pads[p]));
    end
endmodule
