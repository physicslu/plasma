import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge,Timer

async def tick(d):
    await RisingEdge(d.clk)
    await Timer(1,units="ns")

@cocotb.test()
async def guard_reset_and_asynchronous_release(d):
    d.rst_n.value=0; d.permit_i.value=0; d.fault_i.value=1
    d.pad_out.value=0xaaa;d.pad_oe.value=0xfff
    cocotb.start_soon(Clock(d.clk,10,units="ns").start())
    await tick(d)
    assert int(d.permit.value)==0 and int(d.fault.value)==1
    assert str(d.pads.value).lower()=="z"*12
    d.rst_n.value=1;d.permit_i.value=1;d.fault_i.value=0
    await tick(d)
    assert int(d.permit.value)==0
    await tick(d)
    assert int(d.permit.value)==1
    assert int(d.pads.value)==0xaaa
    d.fault_i.value=1
    await Timer(1,units="ns")
    assert str(d.pads.value).lower()=="z"*12
    d.fault_i.value=0
    await Timer(1,units="ns")
    assert int(d.permit.value)==0
    await tick(d)
    assert int(d.permit.value)==0
    await tick(d)
    assert int(d.pads.value)==0xaaa
    d.permit_i.value=0
    await Timer(1,units="ns")
    assert str(d.pads.value).lower()=="z"*12
