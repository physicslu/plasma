// Site GPIO/mux AXI4-Lite candidate. One outstanding transaction per direction.
// Full-word writes only; independent AW/W buffering; no physical MMIO authority.
module site_pin_axi #(
    parameter bit ENABLE_SWD = 1'b1,
    parameter bit ENABLE_UART = 1'b1,
    parameter bit ENABLE_SPI = 1'b1,
    parameter bit ENABLE_IIC = 1'b1
) (
 input logic clk, rst_n, permit, fault, site_busy,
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
 logic aw_pending, w_pending;
 logic [15:0] addr_q;
 logic [31:0] data_q;
 logic [3:0] strb_q;
 logic [47:0] shadow_q, active_route;
 logic [11:0] gpio_dir, gpio_out, gpio_od, gpio_in;
 logic [11:0] irq_mask, irq_rise, irq_fall, irq_status, gpio_prev;
 logic commit, commit_ok, commit_error, route_busy;
 logic done_q, error_q, inflight_q;
 logic [31:0] read_data;
 logic read_valid, write_valid;
 logic [11:0] irq_clear;
 assign awready = rst_n && !aw_pending && !bvalid;
 assign wready = rst_n && !w_pending && !bvalid;
 assign arready = rst_n && !rvalid;
 assign irq = |(irq_status & irq_mask);
 logic write_fire;
 assign write_fire = aw_pending && w_pending && !bvalid;
 always_comb begin
   write_valid = strb_q == 4'hf;
   case (addr_q)
     16'h0010,16'h0014,16'h001c: write_valid = write_valid && !site_busy && !native_lock && !inflight_q && !route_busy && !fault && permit && data_q[31:12]==0;
     16'h0030,16'h0034,16'h0038,16'h003c: write_valid = write_valid && data_q[31:12]==0;
     16'h0048: write_valid = write_valid && data_q==32'h1 && !site_busy && !native_lock && !inflight_q && !route_busy && !fault && permit;
     16'h0050: write_valid = write_valid && data_q[31:1]==0 &&
         (!data_q[0] || ((ENABLE_UART || ENABLE_SPI || ENABLE_IIC) &&
          permit && !fault && !inflight_q && !route_busy && done_q && !error_q));
     16'h0100: write_valid = write_valid && !inflight_q && !route_busy && !site_busy && !native_lock;
     16'h0104: write_valid = write_valid && !inflight_q && !route_busy && !site_busy && !native_lock && data_q[31:16]==0;
     default: write_valid = 1'b0;
   endcase
 end
 assign irq_clear = (write_fire && write_valid && addr_q==16'h003c) ? data_q[11:0] : 12'h0;
 always_comb begin
   read_valid=1'b1; read_data='0;
   case(araddr)
     16'h0000: read_data=32'h504d5558;
     16'h0004: read_data=32'h00010000;
     16'h0008: read_data={28'h0,ENABLE_IIC,ENABLE_SPI,ENABLE_UART,ENABLE_SWD};
     16'h0010: read_data={20'h0,gpio_dir};
     16'h0014: read_data={20'h0,gpio_out};
     16'h0018: read_data={20'h0,gpio_in};
     16'h001c: read_data={20'h0,gpio_od};
     16'h002c: read_data={20'h0,pad_oe};
     16'h0030: read_data={20'h0,irq_mask};
     16'h0034: read_data={20'h0,irq_rise};
     16'h0038: read_data={20'h0,irq_fall};
     16'h003c: read_data={20'h0,irq_status};
     16'h004c: read_data={29'h0,error_q,done_q,inflight_q};
     16'h0050: read_data={31'h0,native_lock};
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
   end else begin
     commit<=0;
     gpio_prev<=gpio_in;
     irq_status<=(irq_status & ~irq_clear) | ((gpio_in & ~gpio_prev)&irq_rise) | ((~gpio_in & gpio_prev)&irq_fall);
     if (commit_ok) begin done_q<=1; inflight_q<=0; end
     if (commit_error) begin error_q<=1; inflight_q<=0; end
     if (awready && awvalid) begin aw_pending<=1; addr_q<=awaddr; end
     if (wready && wvalid) begin w_pending<=1; data_q<=wdata; strb_q<=wstrb; end
     if (write_fire) begin
       aw_pending<=0; w_pending<=0; bvalid<=1; bresp<=write_valid ? 2'b00 : 2'b10;
       if (write_valid) case(addr_q)
         16'h0010: gpio_dir<=data_q[11:0];
         16'h0014: gpio_out<=data_q[11:0];
         16'h001c: gpio_od<=data_q[11:0];
         16'h0030: irq_mask<=data_q[11:0];
         16'h0034: irq_rise<=data_q[11:0];
         16'h0038: irq_fall<=data_q[11:0];
         16'h0048: begin commit<=1; done_q<=0; error_q<=0; inflight_q<=1; end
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
     if (!permit || fault) begin gpio_dir<=0; gpio_out<=0; gpio_od<=0; native_lock<=0; done_q<=0; end
   end
 end
 site_pin_mux #(.ENABLE_SWD(ENABLE_SWD), .ENABLE_UART(ENABLE_UART),
 .ENABLE_SPI(ENABLE_SPI), .ENABLE_IIC(ENABLE_IIC)) mux (.clk(clk),.rst_n(rst_n),.permit(permit),.fault(fault),.site_busy(site_busy | native_lock),
 .commit(commit),.route_shadow(shadow_q),.gpio_out(gpio_out),.gpio_dir(gpio_dir),.gpio_od(gpio_od),
 .engine_out(engine_out),.engine_oe(engine_oe),.pad_in(pad_in),.pad_out(pad_out),.pad_oe(pad_oe),
 .engine_in(engine_in),.gpio_in(gpio_in),.route_active(active_route),.commit_ok(commit_ok),
 .commit_error(commit_error),.route_busy(route_busy));
endmodule
