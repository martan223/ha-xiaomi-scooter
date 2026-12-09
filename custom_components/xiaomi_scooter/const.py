"""Constants for the Xiaomi Mi Scooter BLE integration."""

from __future__ import annotations

DOMAIN = "xiaomi_scooter"

CONF_TRANSPORT = "transport"
CONF_TOKEN = "token"

DEFAULT_SCAN_INTERVAL = 5  # seconds between polls while connected
MIN_SCAN_INTERVAL = 2
MAX_SCAN_INTERVAL = 300

# Name prefixes seen in advertisements (M365, 1S, Pro, Pro 2, Essential, Mi 3)
SCOOTER_NAME_PREFIXES = ("MIScooter", "MiScooter")
NINEBOT_MANUFACTURER_ID = 0x424E  # "NB" - used by Xiaomi/Ninebot scooters

# Energy integration: ignore gaps longer than this (s)
MAX_INTEGRATION_GAP = 60
# |power| below this (W) is treated as noise (BMS current step is 10 mA)
ENERGY_DEADBAND_W = 1.0

# Reset policy of the "energy charged / discharged" counters
CONF_ENERGY_RESET = "energy_reset"
RESET_MIDNIGHT = "midnight"  # every day at local midnight
RESET_IDLE = "idle_24h"  # 24 h after the counter last grew
RESET_SESSION = "session"  # new charge / new ride (after 30 min pause)
RESET_NEVER = "never"  # lifetime counter
ENERGY_RESET_MODES = (RESET_MIDNIGHT, RESET_IDLE, RESET_SESSION, RESET_NEVER)
DEFAULT_ENERGY_RESET = RESET_MIDNIGHT
SESSION_GAP = 30 * 60  # s without charging / riding that starts a new session
IDLE_RESET = 24 * 3600  # s
ENERGY_KEYS = ("energy_charged", "energy_discharged")
# Speed (km/h) above which lock / power off are refused
MOVING_SPEED = 1.0

SERVICE_READ_REGISTERS = "read_registers"
SERVICE_DUMP_REGISTERS = "dump_registers"
