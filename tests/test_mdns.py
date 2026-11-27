from kickr_bridge import mdns, zwift_protocol as zp
from kickr_bridge.dircon import short_uuid
from kickr_bridge.kickr import WAHOO_CONTROL

BROWSE = """Browsing for _wahoo-fitness-tnp._tcp
Timestamp     A/R Flags if Domain                    Service Type              Instance Name
18:06:37.375  Add     2 20 local.                    _wahoo-fitness-tnp._tcp.  Wahoo KICKR ADE2
18:06:37.380  Add     2 20 local.                    _wahoo-fitness-tnp._tcp.  KICKR BRIDGE
"""
LOOKUP = """Lookup Wahoo KICKR ADE2._wahoo-fitness-tnp._tcp.local
18:06:52.740  Wahoo\\032KICKR\\032ADE2._wahoo-fitness-tnp._tcp.local. can be reached at Wahoo-KICKR-ADE2.local.:36866 (interface 20)
 serial-number=214402514 mac-address=B4-6F-2D-00-1E-9D ble-service-uuids=0x1818,0x1826
"""
ADDRESS = """Timestamp     A/R Flags if Hostname                  Address                                      TTL
18:06:55.816  Add     2 20 Wahoo-KICKR-ADE2.local.   192.168.50.203                               120
"""


def test_parse_dns_sd_output():
    assert mdns.parse_browse(BROWSE) == ["Wahoo KICKR ADE2", "KICKR BRIDGE"]
    assert mdns.parse_lookup(LOOKUP) == ("Wahoo-KICKR-ADE2.local", 36866)
    assert mdns.parse_address(ADDRESS) == "192.168.50.203"


def test_txt_records_match_kickr_format():
    services = [short_uuid(0x180A), short_uuid(0x1818), short_uuid(0x1826), short_uuid(0x181C), WAHOO_CONTROL, zp.SERVICE]
    txt = mdns.txt_records("KICKR BRIDGE", services)
    assert txt["ble-service-uuids"] == f"0x1818,0x1826,{zp.SERVICE}"
    assert len(txt["mac-address"].split("-")) == 6
    assert txt["serial-number"].isdigit()
