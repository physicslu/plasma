// Signal adapter only: no protocol engine, CDC, pad or ownership logic.
// AMD native _t=1 releases the output. Master SPI MISO is input-only.
// UART modem signals retain their native active-low polarity.
module site_native_signals (
    input logic swclk, swdio_o, swdio_oe, swclk_oe,
    output logic swdio_i,
    input logic uart_tx, uart_rts_n,
    output logic uart_rx, uart_cts_n,
    input logic spi_sck_o, spi_sck_t, spi_mosi_o, spi_mosi_t,
    input logic spi_cs_o, spi_cs_t,
    output logic spi_miso_i, spi_mosi_i,
    input logic iic_scl_o, iic_scl_t, iic_sda_o, iic_sda_t,
    output logic iic_scl_i, iic_sda_i,
    input logic [11:0] engine_in,
    output logic [11:0] engine_out, engine_oe
);
    assign engine_out = {iic_sda_o, iic_scl_o, spi_cs_o, 1'b0,
                         spi_mosi_o, spi_sck_o, 1'b0, uart_rts_n,
                         1'b0, uart_tx, swdio_o, swclk};
    assign engine_oe = {!iic_sda_t, !iic_scl_t, !spi_cs_t, 1'b0,
                        !spi_mosi_t, !spi_sck_t, 1'b0, 1'b1,
                        1'b0, 1'b1, swdio_oe, swclk_oe};
    assign swdio_i = engine_in[1];
    assign uart_rx = engine_in[3];
    assign uart_cts_n = engine_in[5];
    assign spi_mosi_i = engine_in[7];
    assign spi_miso_i = engine_in[8];
    assign iic_scl_i = engine_in[10];
    assign iic_sda_i = engine_in[11];
    // Endpoints that only drive a pin have no sampled-input consumer here.
    // Explicitly consume the otherwise unused input bits for strict lint.
    logic unused_engine_in;
    assign unused_engine_in = ^{engine_in[0], engine_in[2], engine_in[4],
                                engine_in[6], engine_in[9]};
endmodule
