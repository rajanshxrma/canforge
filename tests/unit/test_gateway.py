import asyncio

import can
import pytest

from canforge.gateway import GatewayNode
from canforge.topology import RelayRule, Zone
from canforge.transport import get_bus


@pytest.mark.asyncio
async def test_gateway_relays_under_new_id_never_reusing_source():
    rule = RelayRule(
        name="test_signal",
        source_zone=Zone.CHASSIS,
        source_id=0x0200,
        dest_zone=Zone.BODY,
        dest_id=0x7A0,
    )
    gw = GatewayNode([rule], backend="virtual", recv_timeout_s=0.01)

    tx_chassis = get_bus("vcan1", "virtual")
    rx_body = get_bus("vcan2", "virtual")

    stop_event = asyncio.Event()
    gw_task = asyncio.create_task(gw.run(stop_event))
    await asyncio.sleep(0.05)  # let the gateway's recv loop start

    tx_chassis.send(can.Message(arbitration_id=0x0200, data=[9, 9], is_extended_id=False))

    # must await via to_thread, not call bus.recv() synchronously here: a
    # blocking call on the event-loop thread would starve the gateway's own
    # asyncio.to_thread-based recv loop from ever being scheduled.
    relayed = await asyncio.to_thread(rx_body.recv, 1.0)
    stop_event.set()
    await asyncio.wait_for(gw_task, timeout=1.0)
    tx_chassis.shutdown()
    rx_body.shutdown()

    assert relayed is not None
    assert relayed.arbitration_id == 0x7A0
    assert relayed.arbitration_id != rule.source_id
    assert list(relayed.data) == [9, 9]
    assert gw.relayed_count == 1


@pytest.mark.asyncio
async def test_gateway_ignores_unmatched_ids():
    rule = RelayRule(
        name="test_signal",
        source_zone=Zone.CHASSIS,
        source_id=0x0200,
        dest_zone=Zone.BODY,
        dest_id=0x7A0,
    )
    stop_event = asyncio.Event()

    tx = get_bus("vcan1_iso", "virtual")
    rx = get_bus("vcan2_iso", "virtual")
    gw2 = GatewayNode([rule], backend="virtual", recv_timeout_s=0.01)
    gw2._rules_by_source = {("vcan1_iso", 0x0200): [rule]}
    send_buses = {"vcan2_iso": rx}
    task = asyncio.create_task(gw2._pump("vcan1_iso", tx, send_buses, stop_event))
    await asyncio.sleep(0.03)

    tx.send(can.Message(arbitration_id=0x0999, data=[1], is_extended_id=False))  # unmatched
    unmatched = rx.recv(timeout=0.1)

    stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)
    tx.shutdown()
    rx.shutdown()

    assert unmatched is None
    assert gw2.relayed_count == 0
