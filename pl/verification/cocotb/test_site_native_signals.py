import cocotb
from cocotb.triggers import Timer

@cocotb.test()
async def native_signal_polarity(d):
    outputs = ["swclk", "swdio_o", "uart_tx", None, "uart_rts_n", None,
               "spi_sck_o", "spi_mosi_o", None, "spi_cs_o", "iic_scl_o", "iic_sda_o"]
    enables = {0: ("swclk_oe", False), 1: ("swdio_oe", False),
               6: ("spi_sck_t", True), 7: ("spi_mosi_t", True),
               9: ("spi_cs_t", True), 10: ("iic_scl_t", True), 11: ("iic_sda_t", True)}
    for name in outputs:
        if name:
            getattr(d, name).value = 0
    for name, active_low in enables.values():
        getattr(d, name).value = int(active_low)
    d.engine_in.value = 0
    await Timer(1, units="ns")
    assert int(d.engine_out.value) == 0
    assert int(d.engine_oe.value) == 0x14
    for bit, name in enumerate(outputs):
        if name:
            getattr(d, name).value = 1
            await Timer(1, units="ns")
            assert int(d.engine_out.value) == 1 << bit
            getattr(d, name).value = 0
    for bit, (name, active_low) in enables.items():
        getattr(d, name).value = int(not active_low)
        await Timer(1, units="ns")
        assert int(d.engine_oe.value) == (0x14 | (1 << bit))
        getattr(d, name).value = int(active_low)
    inputs = {1:"swdio_i",3:"uart_rx",5:"uart_cts_n",7:"spi_mosi_i",
              8:"spi_miso_i",10:"iic_scl_i",11:"iic_sda_i"}
    for bit in range(12):
        d.engine_in.value = 1 << bit
        await Timer(1, units="ns")
        for endpoint, name in inputs.items():
            assert int(getattr(d,name).value) == int(bit == endpoint)
