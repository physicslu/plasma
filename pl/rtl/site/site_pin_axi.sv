// Site GPIO/mux AXI4-Lite, Pin Router ABI 2.0. One outstanding transaction per
// direction; full-word writes only; independent AW/W buffering; no physical
// MMIO authority.
//
// ABI 2.0 write contract (docs/architecture/pin-router-abi-v2.md):
//  - AXI SLVERR = ACCESS error only, a static property of the offset/value:
//    undecoded or read-only offset, WSTRB != F, nonzero reserved bits,
//    COMMIT value != 1, NATIVE_LOCK acquire on an Image without a native
//    protocol. A correct driver never issues one.
//  - Every well-formed write answers OKAY. Whether THIS write took effect is
//    RESULT (0x054): SEQ increments once per OKAY write, ACCEPTED, REASON and
//    the word OFFSET identify it. A rejected write changes no state. Dynamic
//    safety / ownership state (PERMIT, FAULT, site busy, native lease, commit
//    in flight) never produces SLVERR, so an ARM Linux /dev/mem store cannot
//    abort on it.
//  - COMMIT completion is asynchronous: STATUS.DONE/ERROR belong to the
//    accepted COMMIT whose RESULT.SEQ equals STATUS.COMMIT_TAG. They are
//    cleared only by the next ACCEPTED COMMIT (DONE also by safety loss); a
//    rejected write never touches them. Safety loss while a commit is in
//    flight terminates it with ERROR.
//  - STATUS.SAFE is the synchronised EFFECTIVE safety (site_pad_guard
//    permit && !fault), not two raw inputs; SAFETY_GEN counts every
//    safe->unsafe transition so a transient loss cannot hide behind a later
//    good readback. The asynchronous pad guard stays the primary barrier.
module site_pin_axi #(
    parameter bit ENABLE_SWD = 1'b1,
    parameter bit ENABLE_UART = 1'b1,
    parameter bit ENABLE_SPI = 1'b1,
    parameter bit ENABLE_IIC = 1'b1,
    parameter bit ENABLE_SPI_CLOCK_GUARD = 1'b0
) (
 input logic clk, rst_n, permit, fault, site_busy,
 input logic clock_pending,
 output logic clock_site_idle,
 input logic [15:0] awaddr, input logic awvalid, output logic awready,
 input logic [31:0] wdata, input logic [3:0] wstrb, input logic wvalid, output logic wready,
 output logic [1:0] bresp, output logic bvalid, input logic bready,
 input logic [15:0] araddr, input logic arvalid, output logic arready,
 output logic [31:0] rdata, output logic [1:0] rresp, output logic rvalid, input logic rready,
 input logic [11:0] engine_out, engine_oe, pad_in,
 output logic [11:0] pad_out, pad_oe, engine_in,
 output logic irq,
 output logic native_lock
);
 localparam bit HAS_NATIVE = ENABLE_UART || ENABLE_SPI || ENABLE_IIC;
 // RESULT.REASON bits (and the per-offset gating masks built from them).
 localparam logic [4:0] R_SAFETY = 5'h01, R_SITE_BUSY = 5'h02, R_NATIVE_LOCK = 5'h04,
                        R_INFLIGHT = 5'h08, R_STATE = 5'h10;
 logic aw_pending, w_pending;
 logic [15:0] addr_q;
 logic [31:0] data_q;
 logic [3:0] strb_q;
 logic [47:0] shadow_q, active_route;
 logic [11:0] gpio_dir, gpio_out, gpio_od, gpio_in;
 logic [11:0] irq_mask, irq_rise, irq_fall, irq_status, gpio_prev;
 logic commit, commit_ok, commit_error, route_busy, route_configured;
 logic done_q, error_q, inflight_q;
 logic [7:0] seq_q, commit_tag_q, safety_gen_q;
 logic safe_prev_q;
 logic [31:0] result_q;
 logic [31:0] read_data;
 logic read_valid, access_ok, write_ok;
 logic [4:0] conditions, gating, reject;
 logic [11:0] irq_clear;
 logic safe;
 assign safe = permit && !fault;
 // PAD_OE is diagnostic state, not an actuator. With a variable native SPI
 // clock it must not feed the 100 MHz AXI read mux directly. Capture each
 // bit as a sampled level; route/lease sequencing and the actual pad guard
 // still govern output enable without a synchronizer delay. No path waiver.
 logic [11:0] pad_oe_readback;
 generate if (ENABLE_SPI_CLOCK_GUARD) begin : g_oe_status
   (* ASYNC_REG = "TRUE" *) logic [11:0] oe_meta, oe_sync;
   always_ff @(posedge clk) begin
     if (!rst_n) begin oe_meta <= 0; oe_sync <= 0; end
     else begin oe_meta <= pad_oe; oe_sync <= oe_meta; end
   end
   assign pad_oe_readback = oe_sync;
 end else begin : g_oe_direct
   assign pad_oe_readback = pad_oe;
 end endgenerate
 assign awready = rst_n && !aw_pending && !bvalid;
 assign wready = rst_n && !w_pending && !bvalid;
 assign arready = rst_n && !rvalid;
 assign irq = |(irq_status & irq_mask);
 logic write_fire;
 assign write_fire = aw_pending && w_pending && !bvalid;
 // Present dynamic refusal conditions; each offset selects the ones it obeys.
 // Clock changes and route/lease acquisition are mutually exclusive.
 // Preserve the existing RESULT reason encoding (R_INFLIGHT).
 wire clock_change = ENABLE_SPI_CLOCK_GUARD && clock_pending;
 assign clock_site_idle = ENABLE_SPI_CLOCK_GUARD && safe && !site_busy &&
                          !native_lock && !inflight_q && !route_busy &&
                          active_route == 0 && shadow_q == 0 && gpio_dir == 0 &&
                          !aw_pending && !w_pending && !bvalid && !awvalid && !wvalid;
 assign conditions = {!(done_q && !error_q), inflight_q || route_busy || clock_change, native_lock,
                      site_busy, !safe};
 always_comb begin
   access_ok = strb_q == 4'hf;
   gating = 5'h00;
   case (addr_q)
     16'h0010,16'h0014,16'h001c: begin
       access_ok = access_ok && data_q[31:12]==0;
       gating = R_SAFETY | R_SITE_BUSY | R_NATIVE_LOCK | R_INFLIGHT;
     end
     16'h0030,16'h0034,16'h0038,16'h003c: access_ok = access_ok && data_q[31:12]==0;
     16'h0048: begin
       access_ok = access_ok && data_q==32'h1;
       gating = R_SAFETY | R_SITE_BUSY | R_NATIVE_LOCK | R_INFLIGHT;
     end
     16'h0050: begin
       access_ok = access_ok && data_q[31:1]==0 && (!data_q[0] || HAS_NATIVE);
       gating = data_q[0] ? (R_SAFETY | R_INFLIGHT | R_STATE) : 5'h00;
     end
     16'h0100: gating = R_SITE_BUSY | R_NATIVE_LOCK | R_INFLIGHT;
     16'h0104: begin
       access_ok = access_ok && data_q[31:16]==0;
       gating = R_SITE_BUSY | R_NATIVE_LOCK | R_INFLIGHT;
     end
     default: access_ok = 1'b0;
   endcase
   reject = conditions & gating;
   write_ok = access_ok && reject == 5'h00;
 end
 assign irq_clear = (write_fire && write_ok && addr_q==16'h003c) ? data_q[11:0] : 12'h0;
 always_comb begin
   read_valid=1'b1; read_data='0;
   case(araddr)
     16'h0000: read_data=32'h504d5558;
     16'h0004: read_data=32'h00020000;
     16'h0008: read_data={28'h0,ENABLE_IIC,ENABLE_SPI,ENABLE_UART,ENABLE_SWD};
     16'h0010: read_data={20'h0,gpio_dir};
     16'h0014: read_data={20'h0,gpio_out};
     16'h0018: read_data={20'h0,gpio_in};
     16'h001c: read_data={20'h0,gpio_od};
     16'h002c: read_data={20'h0,pad_oe_readback};
     16'h0030: read_data={20'h0,irq_mask};
     16'h0034: read_data={20'h0,irq_rise};
     16'h0038: read_data={20'h0,irq_fall};
     16'h003c: read_data={20'h0,irq_status};
     16'h004c: read_data={8'h0,safety_gen_q,commit_tag_q,2'b0,
                          route_configured && !route_busy,site_busy,safe,
                          error_q,done_q,inflight_q};
     16'h0050: read_data={31'h0,native_lock};
     16'h0054: read_data=result_q;
     16'h0100: read_data=shadow_q[31:0];
     16'h0104: read_data={16'h0,shadow_q[47:32]};
     16'h0140: read_data=active_route[31:0];
     16'h0144: read_data={16'h0,active_route[47:32]};
     default: read_valid=1'b0;
   endcase
 end
 always_ff @(posedge clk) begin
   if (!rst_n) begin
     aw_pending<=0; w_pending<=0; addr_q<=0; data_q<=0; strb_q<=0;
     bvalid<=0; bresp<=0; rvalid<=0; rresp<=0; rdata<=0;
     shadow_q<=0; gpio_dir<=0; gpio_out<=0; gpio_od<=0;
     irq_mask<=0; irq_rise<=0; irq_fall<=0; irq_status<=0; gpio_prev<=0;
     commit<=0; done_q<=0; error_q<=0; inflight_q<=0; native_lock<=0;
     seq_q<=0; commit_tag_q<=0; safety_gen_q<=0; safe_prev_q<=0; result_q<=0;
   end else begin
     commit<=0;
     gpio_prev<=gpio_in;
     safe_prev_q<=safe;
     if (safe_prev_q && !safe) safety_gen_q<=safety_gen_q+8'd1;
     irq_status<=(irq_status & ~irq_clear) | ((gpio_in & ~gpio_prev)&irq_rise) | ((~gpio_in & gpio_prev)&irq_fall);
     if (commit_ok) begin done_q<=1; inflight_q<=0; end
     if (commit_error) begin error_q<=1; inflight_q<=0; end
     if (awready && awvalid) begin aw_pending<=1; addr_q<=awaddr; end
     if (wready && wvalid) begin w_pending<=1; data_q<=wdata; strb_q<=wstrb; end
     if (write_fire) begin
       aw_pending<=0; w_pending<=0; bvalid<=1; bresp<=access_ok ? 2'b00 : 2'b10;
       if (access_ok) begin
         seq_q<=seq_q+8'd1;
         result_q<={addr_q[9:2],3'b0,reject,7'b0,write_ok,seq_q+8'd1};
       end
       if (write_ok) case(addr_q)
         16'h0010: gpio_dir<=data_q[11:0];
         16'h0014: gpio_out<=data_q[11:0];
         16'h001c: gpio_od<=data_q[11:0];
         16'h0030: irq_mask<=data_q[11:0];
         16'h0034: irq_rise<=data_q[11:0];
         16'h0038: irq_fall<=data_q[11:0];
         16'h0048: begin
           commit<=1; done_q<=0; error_q<=0; inflight_q<=1; commit_tag_q<=seq_q+8'd1;
         end
         16'h0050: native_lock<=data_q[0];
         16'h0100: shadow_q[31:0]<=data_q;
         16'h0104: shadow_q[47:32]<=data_q[15:0];
         default: ;
       endcase
     end
     if (bvalid && bready) bvalid<=0;
     if (arready && arvalid) begin
       rvalid<=1; rdata<=read_data; rresp<=read_valid ? 2'b00 : 2'b10;
     end
     if (rvalid && rready) rvalid<=0;
     // Safety loss has priority over everything above: outputs, lease and
     // any success evidence go; an in-flight commit ends with ERROR. Nothing
     // is restored when safety returns (a fresh owner COMMIT is required).
     if (!safe) begin
       gpio_dir<=0; gpio_out<=0; gpio_od<=0; native_lock<=0; done_q<=0;
       if (inflight_q) begin inflight_q<=0; error_q<=1; end
     end
   end
 end
 site_pin_mux #(.ENABLE_SWD(ENABLE_SWD), .ENABLE_UART(ENABLE_UART),
 .ENABLE_SPI(ENABLE_SPI), .ENABLE_IIC(ENABLE_IIC)) mux (.clk(clk),.rst_n(rst_n),.permit(permit),.fault(fault),.site_busy(site_busy | native_lock),
 .commit(commit),.route_shadow(shadow_q),.gpio_out(gpio_out),.gpio_dir(gpio_dir),.gpio_od(gpio_od),
 .engine_out(engine_out),.engine_oe(engine_oe),.pad_in(pad_in),.pad_out(pad_out),.pad_oe(pad_oe),
 .engine_in(engine_in),.gpio_in(gpio_in),.route_active(active_route),.commit_ok(commit_ok),
 .commit_error(commit_error),.route_busy(route_busy),.route_configured(route_configured));
endmodule
