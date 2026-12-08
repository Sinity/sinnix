import json
from contextlib import suppress

from logitech_receiver import base, exceptions, hidpp20
from logitech_receiver.hidpp10_constants import InfoSubRegisters, Registers


class BatteryDevice:
    """Read HID++ features at one address, without configuring the receiver."""

    online = True
    protocol = 2.0

    def __init__(self, handle, address, long_reports):
        self.handle = handle
        self.address = address
        self.long_reports = long_reports
        self.features = hidpp20.FeaturesArray(self)

    def feature_request(self, feature, function=0, *params):
        if feature in self.features:
            return self.request((self.features[feature] << 8) | function, *params)
        return None

    def paired_name(self):
        reply = base.request(
            self.handle,
            0xFF,
            0x8100 | Registers.RECEIVER_INFO,
            InfoSubRegisters.DEVICE_NAME + self.address - 1,
        )
        if reply and len(reply) >= 2:
            return reply[2 : 2 + reply[1]].decode("ascii", errors="replace")
        return None

    def request(self, number, *params):
        return base.request(
            self.handle,
            self.address,
            number,
            *params,
            long_message=self.long_reports,
            protocol=self.protocol,
        )


def sample(device, info):
    reader = hidpp20.Hidpp20()
    status = (
        reader.get_battery_voltage(device)
        or reader.get_battery_unified(device)
        or reader.get_battery_status(device)
        or reader.get_adc_measurement(device)
    )
    if not isinstance(status, tuple):
        return None
    _, battery = status
    identity = reader.get_ids(device)
    name = reader.get_friendly_name(device)
    if not name and not info.isDevice:
        name = device.paired_name()
    if not name:
        name = reader.get_name(device)
    return {
        "name": name.rstrip("\0") if name else None,
        "unit_id": identity[0] if identity else None,
        "battery_percent": battery.level,
        "battery_mv": battery.voltage,
        "battery_status": battery.status.name if battery.status is not None else None,
    }


def batteries():
    for info in base.receivers_and_devices():
        if int(info.vendor_id, 16) != base.LOGITECH_VENDOR_ID:
            continue
        if info.isDevice:
            addresses = (0xFF,)
        else:
            receiver = (
                base.get_known_receiver_info(
                    info.bus_id,
                    int(info.vendor_id, 16),
                    int(info.product_id, 16),
                    info.hidpp_short,
                    info.hidpp_long,
                )
                or {}
            )
            # Unifying and Bolt receivers can pair six devices. Lightspeed
            # receivers address the paired peripheral at slot one.
            default_slots = (
                6 if receiver.get("receiver_kind") in ("unifying", "bolt") else 1
            )
            addresses = range(1, receiver.get("max_devices", default_slots) + 1)
        with suppress(FileNotFoundError, exceptions.NoReceiver):
            handle = base.open_path(info.path)
            if not handle:
                continue
            try:
                for address in addresses:
                    with suppress(exceptions.NoSuchDevice):
                        device = BatteryDevice(
                            handle, address, info.isDevice and not info.hidpp_short
                        )
                        result = sample(device, info)
                        if result is not None:
                            yield result
            finally:
                base.close(handle)


if __name__ == "__main__":
    print(json.dumps({"devices": list(batteries())}))
