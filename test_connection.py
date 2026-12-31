"""Shows which parts of the warehouse are connected.  Run: python test_connection.py

It only reads, so it is safe to run while the warehouse is working.
"""
import time
from pymodbus.client import ModbusTcpClient

MW = 1024  # holding register of %MW0
HEARTBEATS = {"OpenPLC program": 60, "Simulation": 0, "CODESYS": 42}  # %MW number

plc = ModbusTcpClient("127.0.0.1", port=1502)
if not plc.connect():
    raise SystemExit("OFF  OpenPLC Runtime (no answer on port 1502)")
print("ON   OpenPLC Runtime")

seen = []
for _ in range(20):  # watch the heartbeats for 2 seconds
    r = plc.read_holding_registers(MW, count=61)
    if r.isError():
        raise SystemExit(f"Modbus error: {r}")
    seen.append(r.registers)
    time.sleep(0.1)
plc.close()

for name, word in HEARTBEATS.items():
    counting = len({registers[word] for registers in seen}) > 1
    print("ON  " if counting else "OFF ", name)
