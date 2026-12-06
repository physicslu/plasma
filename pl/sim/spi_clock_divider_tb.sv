`timescale 1ns/1ps
module spi_clock_divider_tb;
    logic clk=0, rst_n=0, quiescent=1, request_valid=0;
    logic [31:0] request_div=0;
    logic [15:0] active_div;
    logic pending, denied, ref_clk;
    always #5 clk=~clk;
    spi_clock_divider dut(.clk_100m(clk),.rst_n(rst_n),
        .quiescent(quiescent),.request_valid(request_valid),
        .request_div(request_div),.active_div(active_div),
        .pending(pending),.denied(denied),.ref_clk_o(ref_clk));
    task automatic request(input logic [31:0] n);
        @(negedge clk); request_div=n; request_valid=1;
        @(negedge clk); request_valid=0;
    endtask
    task automatic check_rate(input integer n);
        time start_t;
        request(n);
        wait(!pending);
        if (denied || active_div!==n[15:0]) $fatal(1,"rate denied %0d",n);
        @(posedge ref_clk); start_t=$time;
        @(negedge ref_clk);
        if ($time-start_t!=10*n) $fatal(1,"high width %0d",n);
        start_t=$time;
        @(posedge ref_clk);
        if ($time-start_t!=10*n) $fatal(1,"low width %0d",n);
    endtask
    // Every non-reset transition must follow the divisor active at the
    // beginning of its half-period, including during a rate update.
    time edge_time=0;
    integer edge_div=32;
    always @(ref_clk) if (rst_n) begin
        if (edge_time!=0 && $time-edge_time!=10*edge_div)
            $fatal(1,"short/long pulse: %0t expected %0d",$time-edge_time,10*edge_div);
        edge_time=$time;
        edge_div=int'(active_div);
    end
    initial begin
        repeat(4) @(negedge clk);
        rst_n=1;
        if (active_div!==16'd32 || pending || denied) $fatal(1,"reset default");
        check_rate(32);
        check_rate(250);
        check_rate(25);
        check_rate(5);
        check_rate(1);
        check_rate(2);
        check_rate(3);
        check_rate(32);
        request(0);
        if (!denied || pending || active_div!==16'd32) $fatal(1,"zero accepted");
        request(251);
        if (!denied || pending || active_div!==16'd32) $fatal(1,"out of range accepted");
        request(32'h10001);
        if (!denied || pending || active_div!==16'd32) $fatal(1,"truncation accepted");
        quiescent=0;
        request(5);
        if (!denied || pending || active_div!==16'd32) $fatal(1,"busy accepted");
        quiescent=1;
        @(negedge ref_clk);
        request(5);
        if (!pending) $fatal(1,"expected pending");
        quiescent=0;
        repeat(2) @(negedge clk);
        if (pending || !denied || active_div!==16'd32) $fatal(1,"lost quiescence");
        quiescent=1;
        check_rate(5);
        $display("SPI_CLOCK_DIVIDER_HOST PASS");
        $finish;
    end
    initial begin #1000000; $fatal(1,"watchdog"); end
endmodule
