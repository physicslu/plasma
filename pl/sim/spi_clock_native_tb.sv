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
    task automatic wr(input logic [31:0] addr, data);
        @(negedge clk);
        awaddr=addr; wdata=data; awvalid=1; wvalid=1;
        fork
            begin do @(posedge clk); while(!awready); @(negedge clk); awvalid=0; end
            begin do @(posedge clk); while(!wready); @(negedge clk); wvalid=0; end
        join
        wait(bvalid);
        @(negedge clk);
        if (bresp!==0) $fatal(1,"write response %h at %h",bresp,addr);
        bready=1;
        @(negedge clk); bready=0;
    endtask
    task automatic rd(input logic [31:0] addr,output logic [31:0] data);
        @(negedge clk); araddr=addr; arvalid=1;
        do @(posedge clk); while(!arready);
        @(negedge clk); arvalid=0;
        wait(rvalid); @(negedge clk);
        if (rresp!==0) $fatal(1,"read response %h at %h",rresp,addr);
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
    task automatic configure(input integer n);
        logic [31:0] d;
        wr('h0c,n);
        do rd('h10,d); while(d[0]);
        if(d[1]) $fatal(1,"divider denied");
        rd('h08,d);
        if(d!==n) $fatal(1,"divider readback");
        expect_div=n;
    endtask
    task automatic jedec(input integer mode);
        logic [31:0] d,cr;
        logic [31:0] rx;
        cr=32'h186 | (mode[1]?32'h8:0) | (mode[0]?32'h10:0);
        quiescent=0;
        peer.cpol=mode[1]; peer.cpha=mode[0];
        wr(SPI+'h40,32'ha);
        #(100*expect_div);
        wr(SPI+'h70,1);
        wr(SPI+'h60,cr|32'h60);
        #(100*expect_div);
        wr(SPI+'h68,32'h9f);
        repeat(3) wr(SPI+'h68,0);
        wr(SPI+'h70,0);
        wr(SPI+'h60,cr&~32'h100);
        rx=0;
        for(int i=0;i<4;i++) begin
            do rd(SPI+'h64,d); while(d[0]);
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
        rd(0,d); if(d!==32'h53434431) $fatal(1,"divider ID");
        rd('h08,d); if(d!==32) $fatal(1,"reset divisor");
        configure(250); jedec(0);
        configure(32); for(int m=0;m<4;m++) jedec(m);
        configure(25); jedec(0);
        configure(5); jedec(0);
        configure(1); jedec(0);
        configure(2); jedec(3);
        configure(32); jedec(0);
        quiescent=0; wr('h0c,5); rd('h10,d);
        if(!d[1] || d[0]) $fatal(1,"busy update not denied");
        rd('h08,d); if(d!==32) $fatal(1,"busy changed divider");
        $display("SPI_CLOCK_NATIVE_RESULT PASS");
        $finish;
    end
    initial begin #100000000; $fatal(1,"native clock watchdog"); end
endmodule
