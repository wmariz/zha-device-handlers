import asyncio, struct, sys, types
sys.path.insert(0, r"C:\Users\Waldemar\Claude\zha-device-handlers\zhaquirks\control4")
import c4_helpers as h
import zigpy.types as zt

sent = []


class Dev:
    def __init__(self, channel=25):
        self.ieee = zt.EUI64.convert("00:0f:ff:00:00:05:4f:02")
        self._seq = 0
        self.application = types.SimpleNamespace(state=types.SimpleNamespace(
            network_info=types.SimpleNamespace(channel=channel),
            node_info=types.SimpleNamespace(ieee=zt.EUI64.convert("c0:2c:ed:ff:fe:05:bf:8f"))))

    def get_sequence(self):
        self._seq += 1
        return self._seq

    async def request(self, **kw):
        sent.append(kw)


async def main():
    d = Dev(25)
    # 1) stored 20 vs network 25 -> one write of 25, rate-limited
    h.c4_channel_check(d, 20)
    h.c4_channel_check(d, 20)
    await asyncio.sleep(0.05)
    writes = [s for s in sent if s["data"][2] == 0x02]
    assert len(writes) == 1, sent
    w = writes[0]
    assert w["profile"] == 0xC25D and w["cluster"] == 0x0001 and w["src_ep"] == 2 and w["dst_ep"] == 2
    assert w["data"][3:] == struct.pack("<HBB", 0x000C, 0x20, 25), w["data"].hex()
    assert w["sequence"] == w["data"][1]
    print("write ok:", w["data"].hex())
    # 2) stored == network -> nothing
    sent.clear(); d2 = Dev(20); h.c4_channel_check(d2, 20); await asyncio.sleep(0.05)
    assert not sent
    # 3) periodic check: first message reads, second doesn't
    sent.clear(); d3 = Dev(25)
    h.c4_channel_check(d3); h.c4_channel_check(d3); await asyncio.sleep(0.05)
    assert len(sent) == 1 and sent[0]["data"][2] == 0x00 and sent[0]["data"][3:] == struct.pack("<H", 0x000C)
    print("read ok:", sent[0]["data"].hex())
    # 4) read response to a channel request (0x0C, 0x01, 0x02, unknown 0x0B)
    sent.clear()
    await h.c4_send_read_response(d, 0x33, [0x000C, 0x0001, 0x0002, 0x000B])
    data = sent[0]["data"]
    assert data[:3] == bytes([0x08, 0x33, 0x01])
    exp = (struct.pack("<HBBB", 0x0C, 0, 0x20, 25) + struct.pack("<HBBH", 0x01, 0, 0x21, 10)
           + struct.pack("<HBBH", 0x02, 0, 0x21, 300) + struct.pack("<HB", 0x0B, 0x86))
    assert data[3:] == exp, data.hex()
    print("resp ok:", data.hex())
    # parse back with zigpy to be sure it's a valid ReadAttributesResponse
    from zigpy.zcl import foundation
    rest = data[3:]; recs = []
    while rest:
        r, rest = foundation.ReadAttributeRecord.deserialize(rest); recs.append((r.attrid, r.status, r.value.value if r.value else None))
    print("zigpy parse:", recs)
    # 5) identity attrs in the new responder match the old identity bytes
    sent.clear(); await h.c4_send_read_response(d, 0x01, [8, 9, 10]); new = sent[0]["data"]
    sent.clear(); await h._c4_send_controller_identity(d, "t", zcl_seq=0x01); old = sent[0]["data"]
    assert new == old, (new.hex(), old.hex()); print("identity igual ao antigo")
    # 6) request parsing
    assert h._c4_requested_attrs(bytes.fromhex("0c0001000200")) == [12, 1, 2]
    assert h._c4_requested_attrs(types.SimpleNamespace(attribute_ids=[8, 9])) == [8, 9]
    print("TUDO OK")

asyncio.run(main())
