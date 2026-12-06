`timescale 1ns/1ps
module spi_clock_native_tb;
    logic clk=0, resetn=0, quiescent=1;
    always #5 clk=~clk;
    logic [31:0] awaddr=0,wdata=0,araddr=0,rdata;
    logic [3:0] wstrb=15;
    logic awvalid=0,awready,wvalid=0,wready,bvalid,bready=0;
    logic arvalid=0,arready,rvalid,rready=0;
    logic [1:0] bresp,rresp;
    wire sck_o,sck_t,io0_o,io0_t,ss_o,ss_t;
    tri1 miso;
    wire cs_n=ss_t?1'b1:ss_o;
    wire sck=sck_t?1'b0:sck_o;
    wire mosi=io0_t?1'b0:io0_o;
    spi_clock_poc_wrapper dut (
        .clk_100m(clk),.resetn(resetn),.quiescent(quiescent),
        .S_AXI_awaddr(awaddr),.S_AXI_awprot(3'b0),.S_AXI_awvalid(awvalid),.S_AXI_awready(awready),
        .S_AXI_wdata(wdata),.S_AXI_wstrb(wstrb),.S_AXI_wvalid(wvalid),.S_AXI_wready(wready),
        .S_AXI_bresp(bresp),.S_AXI_bvalid(bvalid),.S_AXI_bready(bready),
        .S_AXI_araddr(araddr),.S_AXI_arprot(3'b0),.S_AXI_arvalid(arvalid),.S_AXI_arready(arready),
        .S_AXI_rdata(rdata),.S_AXI_rresp(rresp),.S_AXI_rvalid(rvalid),.S_AXI_rready(rready),
        .sck_o(sck_o),.sck_t(sck_t),.io0_o(io0_o),.io0_t(io0_t),
        .ss_o(ss_o),.ss_t(ss_t),.io1_i(miso));
    plasma_spi_nor_peer peer(.sck(sck),.mosi(mosi),.cs_n(cs_n),.miso(miso));
    // Bound individual transactions; the global watchdog is only a last resort.
    // Sample handshakes on the rising edge, drive VALID/READY on falling edges.
    localparam int AXI_TIMEOUT_CYCLES = 200000; // 2 ms at 100 MHz
    task automatic wr(input logic [31:0] addr, data);
        bit aw_done, w_done;
        aw_done=0; w_done=0;
        $display("SPI_CLOCK_NATIVE_TRACE write addr=%h data=%h t=%0t",addr,data,$time);
        @(negedge clk);
        awaddr=addr; wdata=data; awvalid=1; wvalid=1;
        for(int i=0;i<AXI_TIMEOUT_CYCLES && (!aw_done || !w_done);i++) begin
            @(posedge clk);
            if(awvalid && awready===1'b1) aw_done=1;
            if(wvalid && wready===1'b1) w_done=1;
            @(negedge clk);
            if(aw_done) awvalid=0;
            if(w_done) wvalid=0;
        end
        if(!aw_done || !w_done)
            $fatal(1,"AXI write request timeout addr=%h AW=%b W=%b",addr,aw_done,w_done);
        for(int i=0;i<AXI_TIMEOUT_CYCLES && bvalid!==1'b1;i++) @(negedge clk);
        if(bvalid!==1'b1) $fatal(1,"AXI B timeout addr=%h",addr);
        if(bresp!==0) $fatal(1,"write response %h at %h",bresp,addr);
        bready=1;
        @(negedge clk); bready=0;
    endtask
    task automatic rd(input logic [31:0] addr,output logic [31:0] data);
        bit ar_done;
        ar_done=0;
        @(negedge clk); araddr=addr; arvalid=1;
        for(int i=0;i<AXI_TIMEOUT_CYCLES && !ar_done;i++) begin
            @(posedge clk);
            if(arready===1'b1) ar_done=1;
            @(negedge clk);
        end
        if(!ar_done) $fatal(1,"AXI AR timeout addr=%h",addr);
        arvalid=0;
        for(int i=0;i<AXI_TIMEOUT_CYCLES && rvalid!==1'b1;i++) @(negedge clk);
        if(rvalid!==1'b1) $fatal(1,"AXI R timeout addr=%h",addr);
        if(rresp!==0) $fatal(1,"read response %h at %h",rresp,addr);
        data=rdata; rready=1;
        @(negedge clk); rready=0;
    endtask
    localparam logic [31:0] SPI=32'h10000;
    integer expect_div=32, edges=0;
    time last_edge;
    always @(negedge cs_n) begin edges=0; last_edge=0; end
    always @(sck) if (cs_n===1'b0) begin
        if (edges>0 && edges<16 && $time-last_edge!=20*expect_div)
            $fatal(1,"SCK period mismatch, divisor %0d interval %0t",expect_div,$time-last_edge);
        last_edge=$time; edges++;
    end
    // Read back actual native idle before the divider is admitted. The
    // guard starts with no evidence after reset and invalidates it on writes.
    task automatic prove_spi_idle;
        logic [31:0] d;
        rd(SPI+'h60,d);
        if(d[1]!==1'b0) $fatal(1,"SPI idle requires disabled controller CR=%h",d);
        rd(SPI+'h70,d);
        if(d[0]!==1'b1) $fatal(1,"SPI idle requires inactive CS SS=%h",d);
        rd(SPI+'h64,d);
        if((d & 32'h1f)!==32'h05) $fatal(1,"SPI idle requires empty FIFOs SR=%h",d);
        rd('h10,d);
        if(d[2]!==1'b1) $fatal(1,"guard did not establish native quiescence status=%h",d);
    endtask
    task automatic configure(input integer n);
        logic [31:0] d;
        prove_spi_idle();
        $display("SPI_CLOCK_NATIVE_TRACE configure div=%0d",n);
        wr('h0c,n);
        for(int i=0;i<10000;i++) begin
            rd('h10,d);
            if(d[0]===1'b0) break;
        end
        if(d[0]!==1'b0) $fatal(1,"divider pending timeout div=%0d status=%h",n,d);
        if(d[1]) $fatal(1,"divider denied");
        rd('h08,d);
        if(d!==n) $fatal(1,"divider readback");
        expect_div=n;
    endtask
    task automatic jedec(input integer mode);
        logic [31:0] d,cr;
        logic [31:0] rx;
        cr=32'h186 | (mode[1]?32'h8:0) | (mode[0]?32'h10:0);
        $display("SPI_CLOCK_NATIVE_TRACE JEDEC div=%0d mode=%0d",expect_div,mode);
        quiescent=0;
        peer.cpol=mode[1]; peer.cpha=mode[0];
        // The native RX/TX models contain XPM FIFOs even with Async_Clk=0.
        // Match the previously proven 50-cycle reset settling interval in
        // local-clock cycles, rather than the former five-cycle interval.
        wr(SPI+'h40,32'ha);
        #(1000*expect_div);
        wr(SPI+'h70,1);
        wr(SPI+'h60,cr|32'h60);
        #(1000*expect_div);
        wr(SPI+'h60,cr);
        rd(SPI+'h64,d);
        $display("SPI_CLOCK_NATIVE_TRACE reset status=%h div=%0d",d,expect_div);
        if(d[2]!==1'b1 || d[0]!==1'b1) $fatal(1,"SPI FIFO reset not idle status=%h",d);
        wr(SPI+'h68,32'h9f);
        repeat(3) wr(SPI+'h68,0);
        rd(SPI+'h64,d);
        $display("SPI_CLOCK_NATIVE_TRACE queued status=%h div=%0d",d,expect_div);
        if(d[2]!==1'b0) $fatal(1,"SPI TX FIFO remained empty after four DTR writes status=%h",d);
        rd(SPI+'h60,d);
        if((d & 32'h19e)!==(cr & 32'h19e)) $fatal(1,"SPI CR before transfer=%h expected=%h",d,cr);
        wr(SPI+'h70,0);
        wr(SPI+'h60,cr&~32'h100);
        rd(SPI+'h60,d);
        $display("SPI_CLOCK_NATIVE_TRACE started CR=%h cs=%b edges=%0d",d,cs_n,edges);
        if((d & 32'h19e)!==(cr & 32'h9e)) $fatal(1,"SPI start CR mismatch %h",d);
        rx=0;
        for(int i=0;i<4;i++) begin
            // 64 native AXI reads are already much longer than one byte at
            // N=250; keep the focused failure below the global watchdog.
            for(int poll=0;poll<64;poll++) begin
                rd(SPI+'h64,d);
                if(poll==0) $display("SPI_CLOCK_NATIVE_TRACE RX byte=%0d status=%h cs=%b edges=%0d",i,d,cs_n,edges);
                if(d[0]===1'b0) break;
                #(40*expect_div);
            end
            if(d[0]!==1'b0)
                $fatal(1,"SPI RX timeout div=%0d mode=%0d byte=%0d status=%h edges=%0d cs=%b",expect_div,mode,i,d,edges,cs_n);
            rd(SPI+'h6c,d); rx={rx[23:0],d[7:0]};
        end
        wr(SPI+'h60,cr);
        wr(SPI+'h70,1);
        wr(SPI+'h60,cr&~32'h2);
        if(rx!==32'hffef4016 || cs_n!==1'b1 || peer.protocol_errors!=0)
            $fatal(1,"JEDEC or release mismatch div %0d mode %0d rx %h errors %0d",expect_div,mode,rx,peer.protocol_errors);
        rd(SPI+'h64,d);
        if(!d[2] || !d[0]) $fatal(1,"FIFO not idle");
        quiescent=1;
        $display("SPI_CLOCK_NATIVE_CHECK div=%0d mode=%0d jedec=%h edges=%0d",expect_div,mode,rx,edges);
    endtask
    initial begin
        logic [31:0] d;
        repeat(20) @(negedge clk); resetn=1;
        #20000;
        $display("SPI_CLOCK_NATIVE_TRACE read divider ID");
        rd(0,d); if(d!==32'h53434431) $fatal(1,"divider ID");
        $display("SPI_CLOCK_NATIVE_TRACE divider ID=%h",d);
        rd('h08,d); if(d!==32) $fatal(1,"reset divisor");
        // Before native idle readback a syntactically valid write must
        // return OKAY with a dynamic refusal, not commit the clock change.
        wr('h0c,250); rd('h10,d);
        if(d[1:0]!==2'b10 || d[2]!==1'b0) $fatal(1,"unproven guard accepted divider");
        rd('h08,d); if(d!==32) $fatal(1,"unproven divider changed");
        configure(250); jedec(0);
        configure(32); for(int m=0;m<4;m++) jedec(m);
        configure(25); jedec(0);
        configure(5); jedec(0);
        configure(1); jedec(0);
        configure(2); jedec(3);
        configure(32); jedec(0);
        prove_spi_idle();
        quiescent=0; wr('h0c,5); rd('h10,d);
        if(!d[1] || d[0]) $fatal(1,"busy update not denied");
        rd('h08,d); if(d!==32) $fatal(1,"busy changed divider");
        $display("SPI_CLOCK_NATIVE_RESULT PASS");
        $finish;
    end
    initial begin #100000000; $fatal(1,"native clock watchdog"); end
endmodule
