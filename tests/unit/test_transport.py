from canforge.transport import get_bus


def test_virtual_bus_round_trip():
    tx = get_bus("vcan0", "virtual")
    rx = get_bus("vcan0", "virtual")
    try:
        import can

        msg = can.Message(arbitration_id=0x123, data=[1, 2, 3], is_extended_id=False)
        tx.send(msg)
        received = rx.recv(timeout=1.0)
        assert received is not None
        assert received.arbitration_id == 0x123
        assert list(received.data) == [1, 2, 3]
    finally:
        tx.shutdown()
        rx.shutdown()


def test_virtual_bus_channels_are_isolated():
    tx0 = get_bus("vcan0", "virtual")
    rx1 = get_bus("vcan1", "virtual")
    try:
        import can

        tx0.send(can.Message(arbitration_id=0x1, data=[], is_extended_id=False))
        received = rx1.recv(timeout=0.2)
        assert received is None
    finally:
        tx0.shutdown()
        rx1.shutdown()


def test_get_bus_rejects_unknown_backend():
    import pytest

    with pytest.raises(ValueError):
        get_bus("vcan0", "not-a-real-backend")
