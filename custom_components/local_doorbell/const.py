DOMAIN = "local_doorbell"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"
CONF_GDXP_PORT = "gdxp_port"
CONF_REGISTRATION_HOST = "registration_host"
CONF_DEVICE_HOST = "device_host"
CONF_DEVICE_MAC = "device_mac"
CONF_DEVICE_MCU_VERSION = "device_mcu_version"
CONF_DEVICE_SOC_VERSION = "device_soc_version"
CONF_DEVICE_HARDWARE_CATEGORY = "device_hardware_category"
CONF_DEVICE_PIR_COUNT = "device_pir_count"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8093

DATA_API = "api"
DATA_CAMERAS = "cameras"
DATA_COORDINATOR = "coordinator"
DATA_WOW_SERVER = "wow_server"
DATA_CMD_SERVER = "cmd_server"
DATA_GDXP_SERVER = "gdxp_server"
DATA_REGISTRATION_ORIGIN = "registration_origin"
DATA_STATUS_PROVIDER = "status_provider"

DEFAULT_WOW_PORT = 9307
DEFAULT_CMD_PORT = 8891
DEFAULT_GDXP_PORT = 9443

FRONTEND_URL_PATH = "/local_doorbell"
FRONTEND_CARD_FILENAME = "local-doorbell-call-card.js"
FRONTEND_CARD_VERSION = "0.8.25"
FRONTEND_CARD_PATH = f"{FRONTEND_URL_PATH}/{FRONTEND_CARD_FILENAME}"
FRONTEND_CARD_URL = (
    f"{FRONTEND_CARD_PATH}?v={FRONTEND_CARD_VERSION}"
)

# Cold XR806 wakes can take just over four seconds to reach the HA command
# listener. This is a maximum wait only; warm connections continue immediately.
FALLBACK_NATIVE_WAKE_GRACE_SECONDS = 10
# Maintenance and OTA are infrequent, non-interactive operations. A live cold
# wake on 2026-08-13 reached the command listener 10.9s after WOW delivery, so
# give these operations a little more room without slowing normal camera use.
MAINTENANCE_NATIVE_WAKE_GRACE_SECONDS = 15
