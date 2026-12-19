"""Public endpoint and region declarations used by the account request base."""

from plugin_mys import BaseMysApi  # noqa: F401
from plugin_account_intake import LEGACY_SHARED_FAKE_FP  # noqa: F401
from gsuid_core.utils.database.utils import SERVER as RECOGNIZE_SERVER, SR_SERVER, ZZZ_SERVER  # noqa: F401
from .api import GET_FP, SAVE_DEVICE, DEVICE_LOGIN, ApiEndpoint  # noqa: F401
