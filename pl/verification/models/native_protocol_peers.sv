// Verification-only external protocol peers for the multi-protocol native
// IP simulation (V1-V3). These model the DEVICE side of the pads; the FPGA
// side is the actual AMD UART16550 / Quad SPI / IIC simulation models.
// Never added to a synthesis fileset.
`timescale 1ns/1ps

// Independent asynchronous UART peer: own bit clock, framing/parity checks.
module plasma_uart_peer (
    input  wire rx,      // DUT TX pad
    output wire tx       // DUT RX pad
);
    real bit_ns = 1000.0;
    int  data_bits = 8;
    bit  parity_en = 1'b0;
    bit  parity_even = 1'b0;
    real stop_bits = 1.0;
    bit  armed = 1'b0;
    byte unsigned rx_q[$];
    int  framing_errors = 0;
    int  parity_errors = 0;
    logic tx_q = 1'b1;
    assign tx = tx_q;

    function automatic bit parity_of(input byte unsigned b);
        bit p = 1'b0;
        for (int i = 0; i < data_bits; i++) p ^= b[i];
        return parity_even ? p : ~p;
    endfunction

    initial forever begin
        byte unsigned b;
        @(negedge rx);
        if (!armed) continue;
        #(bit_ns / 2.0);
        if (rx !== 1'b0) continue;
        b = '0;
        for (int i = 0; i < data_bits; i++) begin
            #(bit_ns);
            b[i] = (rx === 1'b1);
        end
        if (parity_en) begin
            #(bit_ns);
            if ((rx === 1'b1) != parity_of(b)) parity_errors++;
        end
        #(bit_ns);
        if (rx !== 1'b1) framing_errors++;
        rx_q.push_back(b);
        // Re-arm after the first stop-bit sample; never consume a second edge.
    end

    task automatic send(input byte unsigned b, input bit bad_stop = 1'b0,
                        input bit bad_parity = 1'b0, input real gap_bits = 2.0);
        tx_q = 1'b0;
        #(bit_ns);
        for (int i = 0; i < data_bits; i++) begin
            tx_q = b[i];
            #(bit_ns);
        end
        if (parity_en) begin
            tx_q = parity_of(b) ^ bad_parity;
            #(bit_ns);
        end
        tx_q = !bad_stop;
        #(bit_ns * stop_bits);
        tx_q = 1'b1;
        #(bit_ns * gap_bits);
    endtask

    task automatic send_break();
        // A malformed stop is not necessarily a BREAK. Hold RX low for
        // longer than the entire 8N1 word, then restore mark.
        tx_q = 1'b0;
        #(bit_ns * 12.0);
        tx_q = 1'b1;
        #(bit_ns * 2.0);
    endtask

    task automatic clear();
        rx_q.delete();
        framing_errors = 0;
        parity_errors = 0;
    endtask
endmodule

// SPI NOR subset (W25Q-style command set), CPOL/CPHA selectable by the test.
// 9F JEDEC ID, 05 RDSR, 06 WREN, 04 WRDI, 03 READ, 02 PP, 20 SE(4 KiB).
// Busy timings are deliberately short simulation values, not device data.
module plasma_spi_nor_peer (
    input  wire sck,
    input  wire mosi,
    input  wire cs_n,
    output wire miso
);
    bit  cpol = 1'b0;
    bit  cpha = 1'b0;
    time t_pp = 20us;
    time t_se = 40us;
    byte unsigned mem[int unsigned];
    bit  wel = 1'b0;
    bit  wip = 1'b0;
    int  commands = 0;
    int  status_reads = 0;   // RDSR polls vary with timing
    int  programs = 0;
    int  erases = 0;
    int  rejected_writes = 0;
    int  protocol_errors = 0;
    int  idle_level_errors = 0;
    int  partial_bytes = 0;
    int  last_partial_bits = 0;
    logic miso_q = 1'b0;
    assign miso = cs_n ? 1'bz : miso_q;

    byte unsigned cmd;
    int  index;
    int unsigned addr;
    byte unsigned rx_sr, tx_byte;
    int  rx_cnt, tx_idx;
    byte unsigned page_q[$];

    function automatic byte unsigned read_mem(input int unsigned a);
        return mem.exists(a & 24'hFFFFFF) ? mem[a & 24'hFFFFFF] : 8'hFF;
    endfunction

    function automatic byte unsigned status();
        return {6'b0, wel, wip};
    endfunction

    // Called after each complete received byte; returns the next byte to shift.
    function automatic byte unsigned handle(input byte unsigned b);
        if (index == 0) begin
            cmd = b;
            commands++;
            if (b == 8'h05) status_reads++;
            addr = 0;
            page_q.delete();
        end else if (index <= 3 && cmd inside {8'h03, 8'h02, 8'h20}) begin
            addr = {addr[15:0], b};
        end else if (cmd == 8'h02) begin
            page_q.push_back(b);
        end
        index++;
        case (cmd)
            8'h9F: return (index == 1) ? 8'hEF : (index == 2) ? 8'h40 :
                          (index == 3) ? 8'h16 : 8'h00;
            8'h05: return status();
            8'h03: if (index >= 4) begin
                       byte unsigned d = read_mem(addr);
                       addr++;
                       return d;
                   end
            default: ;
        endcase
        return 8'hFF;
    endfunction

    task automatic finish_command();
        if (index == 0) return;
        case (cmd)
            8'h06: if (index == 1) wel = 1'b1; else protocol_errors++;
            8'h04: wel = 1'b0;
            8'h02: if (wel && !wip && index >= 5) begin
                       int unsigned a = addr;
                       foreach (page_q[i]) begin
                           // Page program wraps within the 256-byte page.
                           int unsigned pa = (a & 24'hFFFF00) | ((a + i) & 8'hFF);
                           mem[pa] = read_mem(pa) & page_q[i];
                       end
                       programs++;
                       wel = 1'b0;
                       wip = 1'b1;
                       fork begin #(t_pp); wip = 1'b0; end join_none
                   end else rejected_writes++;
            8'h20: if (wel && !wip && index == 4) begin
                       int unsigned base = addr & 24'hFFF000;
                       for (int unsigned k = 0; k < 4096; k++)
                           if (mem.exists(base + k)) mem.delete(base + k);
                       erases++;
                       wel = 1'b0;
                       wip = 1'b1;
                       fork begin #(t_se); wip = 1'b0; end join_none
                   end else rejected_writes++;
            default: ;
        endcase
    endtask

    task automatic shift_out();
        miso_q = tx_byte[tx_idx];
        if (tx_idx > 0) tx_idx--;
    endtask

    initial forever begin
        @(negedge cs_n);
        if (sck !== cpol) begin protocol_errors++; idle_level_errors++; end
        index = 0; rx_cnt = 0; rx_sr = 0; tx_byte = 8'hFF; tx_idx = 7;
        if (!cpha) shift_out();
        fork : txn
            forever begin
                @(sck);
                if (cs_n !== 1'b0) break;
                // Leading edge leaves the idle level; trailing returns to it.
                if ((sck !== cpol) ^ cpha) begin
                    rx_sr = {rx_sr[6:0], (mosi === 1'b1)};
                    rx_cnt++;
                    if (rx_cnt == 8) begin
                        tx_byte = handle(rx_sr);
                        rx_cnt = 0;
                        tx_idx = 7;
                    end
                end else begin
                    shift_out();
                end
            end
            @(posedge cs_n);
        join_any
        disable txn;
        if (rx_cnt != 0) begin protocol_errors++; partial_bytes++; last_partial_bits = rx_cnt; end
        finish_command();
    end
endmodule

// I2C target: EEPROM (2 address bytes, 24LC256 style) or a 1-address-byte
// register target with programmable clock stretching after each ACK.
module plasma_i2c_peer #(
    parameter logic [6:0] ADDR = 7'h50,
    parameter int ADDR_BYTES = 2,
    parameter int PAGE = 64
) (
    inout wire scl,
    inout wire sda
);
    time t_wr = 50us;
    time stretch = 0;
    int  stretches = 0;
    time stretch_low_total = 0;
    byte unsigned mem[int unsigned];
    int  writes = 0;
    int  reads = 0;
    int  starts = 0;
    int  repeated_starts = 0;
    int  stops = 0;
    bit  busy = 1'b0;
    logic sda_low = 1'b0, scl_low = 1'b0;
    assign sda = sda_low ? 1'b0 : 1'bz;
    assign scl = scl_low ? 1'b0 : 1'bz;

    typedef enum {IDLE, ADDRESS, ACK_ADDR, WRITE, ACK_WRITE, READ, MASTER_ACK} state_e;
    state_e state = IDLE;
    int  bits;
    byte unsigned sr, tx;
    bit  rw, mack, in_txn = 1'b0;
    int  rx_count;
    int unsigned ptr = 0;
    byte unsigned page_q[$];
    int unsigned page_base;

    function automatic byte unsigned read_mem(input int unsigned a);
        return mem.exists(a) ? mem[a] : 8'hFF;
    endfunction

    task automatic commit_write();
        if (page_q.size() != 0) begin
            foreach (page_q[i])
                mem[(page_base & ~(PAGE - 1)) | ((page_base + i) & (PAGE - 1))] = page_q[i];
            writes++;
            page_q.delete();
            if (ADDR_BYTES == 2) begin
                busy = 1'b1;
                fork begin #(t_wr); busy = 1'b0; end join_none
            end
        end
    endtask

    task automatic do_stretch();
        if (stretch != 0) begin
            time t0 = $time;
            scl_low = 1'b1;
            #(stretch);
            scl_low = 1'b0;
            stretches++;
            stretch_low_total += $time - t0;
        end
    endtask

    always @(negedge sda) if (scl === 1'b1) begin
        if (in_txn) repeated_starts++; else starts++;
        in_txn = 1'b1;
        state = ADDRESS; bits = 0; sr = 0; sda_low = 1'b0;
    end
    always @(posedge sda) if (scl === 1'b1 && !sda_low) begin
        if (in_txn) begin
            stops++;
            in_txn = 1'b0;
            if (state inside {WRITE, ACK_WRITE}) commit_write();
            state = IDLE;
            sda_low = 1'b0;
        end
    end
    always @(posedge scl) begin
        case (state)
            ADDRESS, WRITE: begin sr = {sr[6:0], (sda === 1'b1)}; bits++; end
            MASTER_ACK: mack = (sda === 1'b0);
            default: ;
        endcase
    end
    always @(negedge scl) begin
        case (state)
            ADDRESS: if (bits == 8) begin
                if (sr[7:1] == ADDR && !busy) begin
                    rw = sr[0];
                    sda_low = 1'b1;
                    state = ACK_ADDR;
                    rx_count = 0;
                end else begin
                    state = IDLE;   // NACK: leave SDA released
                end
            end
            WRITE: if (bits == 8) begin
                sda_low = 1'b1;
                state = ACK_WRITE;
            end
            ACK_ADDR: begin
                sda_low = 1'b0;
                if (rw) begin
                    reads++;
                    tx = read_mem(ptr); ptr++;
                    sda_low = !tx[7]; bits = 1; state = READ;
                end else begin
                    page_q.delete(); bits = 0; sr = 0; state = WRITE;
                end
                do_stretch();
            end
            ACK_WRITE: begin
                sda_low = 1'b0;
                if (rx_count < ADDR_BYTES) begin
                    ptr = (ADDR_BYTES == 2 && rx_count == 0) ? {sr, 8'h00} : (ptr | sr);
                    if (ADDR_BYTES == 1) ptr = sr;
                    page_base = ptr;
                end else begin
                    page_q.push_back(sr);
                end
                rx_count++;
                bits = 0; sr = 0; state = WRITE;
                do_stretch();
            end
            READ: if (bits < 8) begin
                sda_low = !tx[7 - bits]; bits++;
            end else begin
                sda_low = 1'b0; state = MASTER_ACK;
            end
            MASTER_ACK: if (mack) begin
                tx = read_mem(ptr); ptr++;
                sda_low = !tx[7]; bits = 1; state = READ;
            end else begin
                state = IDLE;
            end
            default: ;
        endcase
    end
endmodule
